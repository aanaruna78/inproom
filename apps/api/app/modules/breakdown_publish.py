"""Publishing an approved breakdown to Jira (INPROOM-331 / story INPROOM-49, agreed 2026-12-16).

A project admin or product owner publishes the tree's approved review (INPROOM-48), named exactly (review,
submission, SHA-256). Preflight checks everything a write needs before anything is written: the approval
fresh now (`breakdown_review.approved`), the publish stage, write mode, the project's approval policy, the
connection, the Jira project, its issue types and required create fields, and the account's Jira
permissions. Then a run lists every approved item in tree order. Skipped items, and everything under them,
are never sent.

The `breakdown_publish` job (app/breakdown/publish_job.py) sends the items parents first, one tool-broker
write each (INPROOM-330: own key, ledger row, evidence and receipt). So a retry, a duplicate request or a
restart never sends a done item again, and a resumed run starts at the failed item. The tree is locked while
a run is active (409 PUBLISH_IN_PROGRESS). Published nodes get the issue key as `published_key`.
"""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, Path, Request
from pydantic import BaseModel, Field
from sqlalchemy import Connection, func, insert, select, update

from app.api_errors import ApiError, conflict
from app.auth import CurrentPrincipal
from app.authz import authorize
from app.breakdown.seen import WITHHELD_TITLE, Seen
from app.connectors.registry import Transports
from app.db import tenant_session
from app.db_schema import breakdown_nodes, breakdown_publish_items, breakdown_publish_runs, breakdown_reviews
from app.idempotency import request_fingerprint, run_idempotent
from app.modules.breakdown import BASE, PROBLEM, _record, _writable, load_tree
from app.processes import runtime

router = APIRouter(tags=["breakdown"])
PUBLISH = "project.requirements.approve"  # project admins and product owners
STAGE = "publish"
OPEN = ("running", "waiting", "held")
REF = r"^[A-Za-z0-9_.:-]+$"
RunStatus = Literal["running", "waiting", "held", "stopped", "finished", "finished_with_failures"]
ItemState = Literal["pending", "skipped", "blocked", "done", "waiting", "failed", "held"]


class PublishIn(BaseModel):
    review_id: uuid.UUID
    submission: int = Field(ge=1, description="The approved submission, as the review shows it (INPROOM-327)")
    proposal_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    skip: list[Annotated[str, Field(min_length=1, max_length=100, pattern=REF)]] = Field(
        default=[], max_length=500, description="Item refs to leave out; their children are left out too"
    )


class SettleIn(BaseModel):
    outcome: Literal["found", "not_sent"] = Field(
        description="found: it is in Jira as `jira_key` (checked); not_sent: it is not, publishing sends it"
    )
    jira_key: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]*-[0-9]+$", max_length=40)
    reason: str = Field(min_length=1, max_length=500)


class Check(BaseModel):
    check: str
    ok: bool
    reason: str | None = None


class PublishItem(BaseModel):
    ref: str
    parent_ref: str | None
    node_id: uuid.UUID | None
    action: Literal["create", "update", "reuse"]
    kind: str
    title: str
    state: ItemState
    jira_key: str | None
    link: str | None
    code: str | None
    reason: str | None
    details: dict[str, Any] | None  # a conflict: {conflicts: {field: {approved_current, live, new}}}
    retry_at: datetime | None
    attempts: int
    withheld: bool = False
    withheld_reason: str | None = None


class PublishSummary(BaseModel):
    id: uuid.UUID
    review_id: uuid.UUID
    submission: int
    status: RunStatus
    counts: dict[str, int]
    error: dict[str, Any] | None
    created_by: str
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None


class PublishRun(PublishSummary):
    proposal_entry: int
    proposal_version: int
    proposal_sha256: str
    skip: list[str]
    checks: list[Check]
    items: list[PublishItem]
    version: int


# ------------------------------------------------------------------------------------------ helpers
def counts(items: list[dict[str, Any]]) -> dict[str, int]:
    """Created, updated, reused (done by action), and every other state."""
    out = {"created": 0, "updated": 0, "reused": 0, "skipped": 0, "failed": 0, "blocked": 0}
    out |= {"pending": 0, "waiting": 0, "held": 0, "total": len(items)}
    done = {"create": "created", "update": "updated", "reuse": "reused"}
    for i in items:
        out[done[i["action"]] if i["state"] == "done" else i["state"]] += 1
    return out


def tree_parents(conn: Connection, tree_id: Any) -> dict[str, str | None]:
    """ref -> its parent's ref, from the tree (the hierarchy skips and readiness follow)."""
    n = breakdown_nodes.c
    rows = conn.execute(select(n.id, n.ref, n.parent_id).where(n.tree_id == tree_id)).mappings().all()
    by_id = {r["id"]: r["ref"] for r in rows}
    return {r["ref"]: by_id.get(r["parent_id"]) for r in rows}


def plan_items(proposal: dict[str, Any], parents: dict[str, str | None], skip: set[str]) -> list[dict]:
    """The run's items from the approved body, in its (tree) order, with skips carried down to children."""
    items = [i for i in proposal["body"].get("items") or [] if isinstance(i, dict)]
    refs = {i["ref"] for i in items}
    out, skipped = [], set()
    for position, i in enumerate(items):
        parent = parents.get(i["ref"])
        parent = parent if parent in refs else None
        if (fields_parent := (i.get("fields") or {}).get("parent")) and "ref" in (fields_parent or {}):
            parent = fields_parent["ref"]
        gone = i["ref"] in skip or (parent is not None and parent in skipped)
        if gone:
            skipped.add(i["ref"])
        out.append(
            {
                "ref": i["ref"],
                "parent_ref": parent,
                "node_id": i.get("node_id"),
                "action": i["action"],
                "position": position,
                "state": "skipped" if gone else "pending",
            }
        )
    return out


def load_run(
    conn: Connection, project_id: uuid.UUID, run_id: uuid.UUID, *, lock: bool = False
) -> dict[str, Any]:
    pr = breakdown_publish_runs.c
    stmt = select(breakdown_publish_runs).where(pr.id == run_id, pr.project_id == project_id)
    row = conn.execute(stmt.with_for_update() if lock else stmt).mappings().first()
    if row is None:
        raise ApiError(404, "PUBLISH_RUN_NOT_FOUND", "Not found", "No such publish run in this project")
    return dict(row)


def run_items(conn: Connection, run_id: Any) -> list[dict[str, Any]]:
    pi = breakdown_publish_items.c
    stmt = select(breakdown_publish_items).where(pi.run_id == run_id).order_by(pi.position)
    return [dict(r) for r in conn.execute(stmt).mappings()]


def submission_of(conn: Connection, run: dict[str, Any]) -> int:
    review = conn.execute(select(breakdown_reviews).where(breakdown_reviews.c.id == run["review_id"]))
    return review.mappings().one()["submission"]


def run_body(conn: Connection, project: dict[str, Any], run: dict[str, Any], checks=None) -> dict[str, Any]:
    """The receipt, as the reader may see it: an item written from a hidden source keeps only what names
    it."""
    from app.modules.breakdown_review import submissions

    review = dict(
        conn.execute(select(breakdown_reviews).where(breakdown_reviews.c.id == run["review_id"]))
        .mappings()
        .one()
    )
    p = next(
        x
        for x in submissions(conn, review)
        if (x["entry"], x["version"]) == (run["proposal_entry"], run["proposal_version"])
    )
    approved = {i["ref"]: i for i in p["body"].get("items") or []}
    seen = Seen(conn, project)
    items = []
    for x in run_items(conn, run["id"]):
        a = approved.get(x["ref"]) or {}
        reason = seen.why_not(a.get("source_refs") or [])
        items.append(
            {k: x[k] for k in ("ref", "parent_ref", "node_id", "action", "state", "jira_key", "link")}
            | {k: x[k] for k in ("code", "reason", "retry_at", "attempts")}
            | {
                "kind": a.get("kind") or "story",
                "title": WITHHELD_TITLE if reason else a.get("title") or x["ref"],
                "details": None if reason else x["details"],
                "withheld": reason is not None,
                "withheld_reason": reason,
            }
        )
    keys = ("id", "review_id", "status", "error", "created_by", "created_at", "updated_at", "finished_at")
    return PublishRun(
        **{k: run[k] for k in keys},
        submission=review["submission"],
        counts=counts(items),
        proposal_entry=run["proposal_entry"],
        proposal_version=run["proposal_version"],
        proposal_sha256=run["proposal_sha256"],
        skip=run["skip"],
        checks=checks or [],
        items=items,
        version=run["version"],
    ).model_dump(mode="json")


# ---------------------------------------------------------------------------------------- preflight
def _db_checks(
    conn: Connection, actor: runtime.Actor, project: dict[str, Any], body: PublishIn
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """The checks the database answers, and what the Jira checks need: {review, instance, proposal,
    target}."""
    from app.modules.breakdown_review import approved
    from app.modules.settings import current_settings

    checks: list[dict[str, Any]] = []
    ctx: dict[str, Any] | None = None
    try:
        a = approved(conn, actor, project)
    except ApiError as exc:
        checks.append({"check": "approval", "ok": False, "reason": exc.detail})
    else:
        review, p = a["review"], a["proposal"]
        named = (body.review_id, body.submission, body.proposal_sha256)
        if named != (review["id"], review["submission"], p["sha256"]):
            checks.append(
                {
                    "check": "approval",
                    "ok": False,
                    "reason": f"the approved review is submission {review['submission']} of review "
                    f"{review['id']} ({p['sha256'][:12]}): publish exactly that",
                }
            )
        else:
            checks.append({"check": "approval", "ok": True})
            ctx = {"review": review, "proposal": p}
    if ctx is not None:
        instance = runtime.load(conn, project["id"], ctx["review"]["instance_id"])
        ctx["instance"] = instance
        if instance["process_version"] < 2:
            checks.append(
                {
                    "check": "process",
                    "ok": False,
                    "reason": "this review was approved before publishing existed: submit the breakdown "
                    "again and have it accepted",
                }
            )
        elif instance["status"] == "held":
            checks.append(
                {"check": "process", "ok": False, "reason": "publishing is held: a project admin settles it"}
            )
        elif instance["stage"] != STAGE or instance["status"] != "active":
            checks.append(
                {
                    "check": "process",
                    "ok": False,
                    "reason": f"the review is at {instance['stage']}, not publish",
                }
            )
        else:
            checks.append({"check": "process", "ok": True})
    settings = current_settings(conn, project["tenant_id"], project).settings
    if settings.write_mode != "approved_writes":
        checks.append(
            {
                "check": "write_mode",
                "ok": False,
                "reason": f"the project is {settings.write_mode}: set it to approved_writes to write to Jira",
            }
        )
    else:
        checks.append({"check": "write_mode", "ok": True})
    if "requirement" not in settings.approvals.required_scopes:
        checks.append(
            {
                "check": "approval_policy",
                "ok": False,
                "reason": "the project's approval policy does not accept requirement approvals for writes: "
                "add requirement to its required approval scopes",
            }
        )
    else:
        checks.append({"check": "approval_policy", "ok": True})
    if ctx is not None:
        refs = {i["ref"] for i in ctx["proposal"]["body"].get("items") or []}
        if unknown := sorted(set(body.skip) - refs):
            checks.append(
                {
                    "check": "skip",
                    "ok": False,
                    "reason": f"not items of this approval: {', '.join(unknown[:10])}",
                }
            )
        ctx["target"] = ctx["proposal"]["target"] or {}
    return checks, ctx


def _jira_checks(
    request: Request,
    principal: Any,
    transports: dict[str, Any],
    project_id: uuid.UUID,
    p: dict[str, Any],
    skip: set[str],
) -> list[dict[str, Any]]:
    """What Jira answers, before anything is written: the project, issue types, required fields, rights."""
    from app.connectors.base import ProviderError
    from app.tools import writes
    from app.tools.jira_write import JiraWrite
    from app.tools.reads import Call

    call = Call(request, principal, project_id, transports)
    try:
        provider, source = JiraWrite._open(call, p["target"] or {})
    except (writes.NotSent, writes.Refused) as exc:
        return [{"check": "connection", "ok": False, "reason": str(exc)}]
    checks = [{"check": "connection", "ok": True}]
    items = [i for i in p["body"].get("items") or [] if i["ref"] not in skip]
    try:
        try:
            _, types = provider.get_project(source["jira_key"])
        except ProviderError as exc:
            return checks + [{"check": "jira_project", "ok": False, "reason": f"{source['jira_key']}: {exc}"}]
        checks.append({"check": "jira_project", "ok": True})
        have = {t.id for t in types}
        creates = [i for i in items if i["action"] == "create"]
        used = sorted({(i["fields"].get("issuetype") or {}).get("id") for i in creates} - {None})
        missing = [t for t in used if t not in have]
        checks.append(
            {"check": "issue_types", "ok": not missing}
            | ({"reason": f"no longer in {source['jira_key']}: {', '.join(missing)}"} if missing else {})
        )
        lacking: list[str] = []
        for type_id in (t for t in used if t in have):
            required = [
                f.id
                for f in provider.create_fields(source["jira_key"], type_id)
                if f.required and not f.has_default and f.id not in ("project", "issuetype", "summary")
            ]
            for i in (i for i in creates if (i["fields"].get("issuetype") or {}).get("id") == type_id):
                gaps = [f for f in required if f not in i["fields"]]
                if gaps:
                    lacking.append(f"{i['title'][:60]} needs {', '.join(gaps)}")
        checks.append(
            {"check": "required_fields", "ok": not lacking}
            | ({"reason": "; ".join(lacking)[:500] + ": submit the breakdown again"} if lacking else {})
        )
        perms = provider.my_permissions(source["jira_key"])
        need = ["CREATE_ISSUES"] if creates else []
        need += ["EDIT_ISSUES"] if any(i["action"] == "update" for i in items) else []
        denied = [x for x in need if not perms.get(x)]
        checks.append(
            {"check": "jira_permissions", "ok": not denied}
            | ({"reason": f"the connection's Jira account lacks {', '.join(denied)}"} if denied else {})
        )
    except ProviderError as exc:
        checks.append({"check": "jira", "ok": False, "reason": f"Jira could not be read: {exc}"})
    finally:
        provider.close()
    return checks


def _refused(checks: list[dict[str, Any]]) -> ApiError:
    failed = [c for c in checks if not c["ok"]]
    return ApiError(
        409,
        "PUBLISH_PREFLIGHT_FAILED",
        "Nothing was written",
        "Publishing cannot start: " + "; ".join(f"{c['check']}: {c['reason']}" for c in failed)[:500],
        checks=checks,
    )


# ------------------------------------------------------------------------------------------- routes
@router.post(
    BASE + "/publish",
    status_code=202,
    response_model=PublishRun,
    summary="Publish the approved breakdown to Jira, item by item, parents first (project admins and product "
    "owners). Every check runs before anything is written. Posting again resumes the review's run at its "
    "failed items; done items are never sent again",
    responses={s: PROBLEM for s in (403, 404, 409, 422)},
)
def publish(
    request: Request,
    principal: CurrentPrincipal,
    transports: Transports,
    project_id: uuid.UUID,
    body: PublishIn,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    def handler(conn: Connection) -> tuple[int, dict[str, Any]]:
        from app.sync import queue

        access = authorize(conn, principal, request, PUBLISH, project_id, lock="no_key")
        _writable(access.project)
        actor = runtime.Actor(principal, access.member_roles, getattr(request.state, "trace_id", None))
        checks, ctx = _db_checks(conn, actor, access.project, body)
        if ctx is None or not all(c["ok"] for c in checks):
            raise _refused(checks)
        p, review = ctx["proposal"], ctx["review"]
        checks += _jira_checks(request, principal, transports, project_id, p, set(body.skip))
        if not all(c["ok"] for c in checks):
            raise _refused(checks)
        pr = breakdown_publish_runs.c
        tree = load_tree(conn, project_id, lock=True)
        latest = (
            conn.execute(
                select(breakdown_publish_runs)
                .where(pr.review_id == review["id"])
                .order_by(pr.created_at.desc())
                .limit(1)
                .with_for_update()
            )
            .mappings()
            .first()
        )
        same = latest is not None and (latest["proposal_entry"], latest["proposal_version"]) == (
            p["entry"],
            p["version"],
        )
        skip = sorted(set(body.skip))
        if same and latest["status"] == "finished" and skip == sorted(latest["skip"]):  # nothing to do
            return 200, run_body(conn, access.project, dict(latest), checks)
        if same:
            run = dict(latest)
            done = {x["ref"] for x in run_items(conn, run["id"]) if x["state"] == "done"}
            if blocked := sorted(set(skip) & done):
                raise conflict(
                    "ITEM_ALREADY_PUBLISHED", f"Already in Jira, cannot be skipped: {', '.join(blocked[:10])}"
                )
            planned = {x["ref"]: x for x in plan_items(p, tree_parents(conn, tree["id"]), set(skip))}
            pi = breakdown_publish_items.c
            for x in run_items(conn, run["id"]):
                if x["state"] == "done":
                    continue
                want = planned[x["ref"]]["state"]  # skipped now, or pending again (a resume)
                if x["state"] != want or x["state"] in ("failed", "blocked", "waiting", "held"):
                    again = x["state"] == "failed"  # a final failure: a new write, the cause fixed or not
                    conn.execute(
                        update(breakdown_publish_items)
                        .where(pi.id == x["id"])
                        .values(
                            state=want,
                            code=None,
                            reason=None,
                            details=None,
                            retry_at=None,
                            attempts=0,
                            send_round=pi.send_round + (1 if again else 0),
                            updated_at=func.now(),
                        )
                    )
            conn.execute(
                update(breakdown_publish_runs)
                .where(pr.id == run["id"])
                .values(
                    status="running",
                    skip=skip,
                    error=None,
                    finished_at=None,
                    version=pr.version + 1,
                    created_by=principal.user_id,
                    creator_roles=sorted(principal.roles),
                    updated_at=func.now(),
                )
            )
            action = "breakdown.publish.resumed"
        else:
            # a node already in Jira (an earlier run) is never created again (INPROOM-332)
            n = breakdown_nodes.c
            creates = {
                uuid.UUID(i["node_id"])
                for i in p["body"].get("items") or []
                if i["action"] == "create" and i.get("node_id") and i["ref"] not in skip
            }
            published = conn.execute(
                select(n.ref, n.published_key).where(n.id.in_(creates), n.published_key.is_not(None))
            ).all()
            if published:
                names = ", ".join(f"{r.ref} ({r.published_key})" for r in published[:10])
                raise conflict(
                    "ITEM_ALREADY_PUBLISHED",
                    f"Already in Jira from an earlier run; this approval would create them again: {names}",
                )
            run_id = conn.execute(
                insert(breakdown_publish_runs)
                .values(
                    tenant_id=principal.tenant_id,
                    project_id=project_id,
                    review_id=review["id"],
                    instance_id=review["instance_id"],
                    proposal_entry=p["entry"],
                    proposal_version=p["version"],
                    proposal_sha256=p["sha256"],
                    skip=skip,
                    created_by=principal.user_id,
                    creator_roles=sorted(principal.roles),
                )
                .returning(pr.id)
            ).scalar_one()
            run = {"id": run_id}
            planned = plan_items(p, tree_parents(conn, tree["id"]), set(skip))
            conn.execute(
                insert(breakdown_publish_items),
                [
                    {"tenant_id": principal.tenant_id, "run_id": run_id}
                    | x
                    | {"node_id": uuid.UUID(x["node_id"]) if x["node_id"] else None}
                    for x in planned
                ],
            )
            action = "breakdown.publish.started"
        queue.enqueue(conn, principal.tenant_id, project_id, "breakdown_publish", run["id"], "manual")
        run = load_run(conn, project_id, run["id"])
        _record(
            conn,
            principal,
            request,
            action,
            project_id,
            "breakdown_publish_run",
            run["id"],
            {
                "review_id": str(review["id"]),
                "submission": review["submission"],
                "skip": skip,
                "proposal_sha256": p["sha256"],
            },
        )
        return 202, run_body(conn, access.project, run, checks)

    fingerprint = request_fingerprint(
        "POST", (BASE + "/publish").format(project_id=project_id), body.model_dump(mode="json")
    )
    return run_idempotent(principal.tenant_id, idempotency_key, fingerprint, handler)


@router.get(
    BASE + "/publish",
    response_model=list[PublishSummary],
    summary="The breakdown's publish runs, newest first (readers)",
    responses={403: PROBLEM, 404: PROBLEM},
)
def list_runs(request: Request, principal: CurrentPrincipal, project_id: uuid.UUID):
    with tenant_session(principal.tenant_id) as conn:
        authorize(conn, principal, request, "project.read", project_id)
        pr = breakdown_publish_runs.c
        rows = conn.execute(
            select(breakdown_publish_runs, breakdown_reviews.c.submission)
            .join(breakdown_reviews, breakdown_reviews.c.id == pr.review_id)
            .where(pr.project_id == project_id)
            .order_by(pr.created_at.desc(), pr.id)
        ).mappings()
        out = []
        for r in rows:
            run = dict(r)
            items = run_items(conn, run["id"])
            out.append(PublishSummary(**run, counts=counts(items)).model_dump(mode="json"))
        return out


@router.get(
    BASE + "/publish/{publish_run_id}",
    response_model=PublishRun,
    summary="A publish run's receipt: every item with its state, Jira key and link, or why it failed (a "
    "conflict shows the live and approved values); and the counts. Hidden-source items are withheld "
    "(readers)",
    responses={403: PROBLEM, 404: PROBLEM},
)
def get_run(request: Request, principal: CurrentPrincipal, project_id: uuid.UUID, publish_run_id: uuid.UUID):
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, "project.read", project_id)
        return run_body(conn, access.project, load_run(conn, project_id, publish_run_id))


# --------------------------------------------------------------------------------------- settling
def _found_in_jira(
    request: Request,
    principal: Any,
    transports: dict[str, Any],
    project_id: uuid.UUID,
    target: dict[str, Any],
    item: dict[str, Any],
    key: str,
) -> str:
    """The issue's link, when `key` is the approved item in the target project (the same issue for an update
    or reuse; the approved summary and type for a create). Else 409 SETTLE_KEY_MISMATCH, with why."""
    from app.connectors.base import ProviderError
    from app.tools import writes
    from app.tools.jira_write import JiraWrite
    from app.tools.reads import Call

    def mismatch(why: str) -> ApiError:
        return conflict("SETTLE_KEY_MISMATCH", f"{key} is not this item: {why}")

    try:
        provider, source = JiraWrite._open(Call(request, principal, project_id, transports), target)
    except (writes.NotSent, writes.Refused) as exc:
        raise ApiError(503, "TOOL_PROVIDER_UNAVAILABLE", "Jira cannot be checked", str(exc)) from None
    try:
        issue = provider.get_issue(key, ["summary", "issuetype", "project"])
        link = JiraWrite._link(provider, key)
    except ProviderError as exc:
        raise ApiError(503, "TOOL_PROVIDER_UNAVAILABLE", "Jira cannot be checked", str(exc)) from None
    finally:
        provider.close()
    if issue is None:
        raise mismatch("Jira has no such issue, or the connection cannot see it")
    fields = issue.get("fields") or {}
    if issue.get("key") != key:
        raise mismatch(f"it was moved to {issue.get('key')}")
    if (fields.get("project") or {}).get("key") != source["jira_key"]:
        raise mismatch(f"it is not in {source['jira_key']}")
    approved = item.get("fields") or {}
    if item["action"] != "create":
        if key != item.get("key"):
            raise mismatch(f"the approved item is {item.get('key')}")
        return link
    if (fields.get("issuetype") or {}).get("id") != (approved.get("issuetype") or {}).get("id"):
        raise mismatch("its issue type is not the approved one")
    if (fields.get("summary") or "").strip() != (approved.get("summary") or "").strip():
        raise mismatch("its summary is not the approved one")
    return link


@router.post(
    BASE + "/publish/{publish_run_id}/items/{item_ref}/settle",
    response_model=PublishRun,
    summary="Settle a held item, whose write Jira may or may not have done (project admins). found: it is in "
    "Jira as jira_key (checked against the approved item), so it is done; not_sent: it is not, so publishing "
    "sends it once. Either way the run goes on. A retry with the same Idempotency-Key answers the same",
    responses={s: PROBLEM for s in (400, 403, 404, 409, 422, 503)},
)
def settle_item(
    request: Request,
    principal: CurrentPrincipal,
    transports: Transports,
    project_id: uuid.UUID,
    publish_run_id: uuid.UUID,
    item_ref: Annotated[str, Path(min_length=1, max_length=100, pattern=REF)],
    body: SettleIn,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    from app.tools import broker

    if body.outcome == "found" and not body.jira_key:
        raise ApiError(422, "SETTLE_KEY_REQUIRED", "Invalid request", "found needs the issue's jira_key")

    ref = item_ref

    def handler(conn: Connection) -> tuple[int, dict[str, Any]]:
        from app.db_schema import process_effects
        from app.modules.breakdown_review import submissions
        from app.sync import queue

        access = authorize(conn, principal, request, "project.settings.update", project_id, lock="no_key")
        _writable(access.project)
        actor = runtime.Actor(principal, access.member_roles, getattr(request.state, "trace_id", None))
        run = load_run(conn, project_id, publish_run_id, lock=True)
        item = next((x for x in run_items(conn, run["id"]) if x["ref"] == ref), None)
        if item is None:
            raise ApiError(404, "PUBLISH_ITEM_NOT_FOUND", "Not found", "No such item in this run")
        if item["state"] != "held":
            raise conflict("PUBLISH_NOTHING_TO_SETTLE", f"The item is {item['state']}, not held")
        row = runtime.load(conn, project_id, run["instance_id"], lock=True)
        pe = process_effects.c
        effect = (
            conn.execute(
                select(process_effects).where(
                    pe.instance_id == row["id"], pe.entry == row["entry"], pe.status == "unknown"
                )
            )
            .mappings()
            .first()
        )
        key = (
            broker.effect_key(effect["proposal_id"], "jira.write", ref, item["send_round"])
            if effect
            else None
        )
        if effect is None or effect["key"] != key:
            raise conflict(
                "PUBLISH_NOTHING_TO_SETTLE", "This item's write is not the one whose result is unknown"
            )
        review = dict(
            conn.execute(select(breakdown_reviews).where(breakdown_reviews.c.id == run["review_id"]))
            .mappings()
            .one()
        )
        p = next(
            x
            for x in submissions(conn, review)
            if (x["entry"], x["version"]) == (run["proposal_entry"], run["proposal_version"])
        )
        approved = next(i for i in p["body"]["items"] if i["ref"] == ref)
        pi = breakdown_publish_items.c
        if body.outcome == "found":
            assert body.jira_key is not None
            link = _found_in_jira(
                request, principal, transports, project_id, p["target"] or {}, approved, body.jira_key
            )
            result = {"action": approved["action"], "key": body.jira_key, "link": link, "settled": True}
            runtime.settle(conn, actor, row, "succeeded", body.reason, key=key, result=result)
            conn.execute(
                update(breakdown_publish_items)
                .where(pi.id == item["id"])
                .values(
                    state="done",
                    jira_key=body.jira_key,
                    link=link,
                    code=None,
                    reason=None,
                    updated_at=func.now(),
                )
            )
            if item["node_id"] is not None:
                n = breakdown_nodes.c
                conn.execute(
                    update(breakdown_nodes)
                    .where(n.id == item["node_id"])
                    .values(published_key=body.jira_key, published_at=func.now(), published_run_id=run["id"])
                )
        else:
            runtime.settle(conn, actor, row, "send_again", body.reason, key=key)
            conn.execute(
                update(breakdown_publish_items)
                .where(pi.id == item["id"])
                .values(state="pending", code=None, reason=None, attempts=0, updated_at=func.now())
            )
        pr = breakdown_publish_runs.c
        conn.execute(
            update(breakdown_publish_runs)
            .where(pr.id == run["id"])
            .values(
                status="running", error=None, finished_at=None, version=pr.version + 1, updated_at=func.now()
            )
        )
        queue.enqueue(conn, principal.tenant_id, project_id, "breakdown_publish", run["id"], "manual")
        _record(
            conn,
            principal,
            request,
            "breakdown.publish.settled",
            project_id,
            "breakdown_publish_run",
            run["id"],
            {"ref": ref, "outcome": body.outcome, "jira_key": body.jira_key},
        )
        return 200, run_body(conn, access.project, load_run(conn, project_id, run["id"]))

    path = (BASE + "/publish/{run}/items/{ref}/settle").format(
        project_id=project_id, run=publish_run_id, ref=ref
    )
    fingerprint = request_fingerprint("POST", path, body.model_dump(mode="json"))
    return run_idempotent(principal.tenant_id, idempotency_key, fingerprint, handler)
