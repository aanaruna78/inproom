"""Breakdown review: submitting the exact Jira changes for approval (INPROOM-323 / story INPROOM-48, agreed
2026-12-14).

A review is a `breakdown-review` process instance (a reserved built-in: processes/breakdown-review@1.yaml).
Submitting builds the write plan's Jira payloads (app/breakdown/payload.py) and submits them as the next
INPROOM-43 proposal version to the instance's `review` stage: SHA-256 of the canonical content, with the
source revisions the cited requirements come from pinned, so a changed or hidden source makes an approval
stale. The same content again is the same version. While a version awaits a decision the tree is locked
(409 TREE_IN_REVIEW). Nothing here writes to Jira: publishing is INPROOM-49.
"""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import Connection, func, insert, select, update

from app import audit
from app.api_errors import ApiError, conflict
from app.auth import CurrentPrincipal
from app.authz import authorize, policy
from app.breakdown import payload as payloads
from app.breakdown import published, review_diff
from app.breakdown.seen import WITHHELD_TITLE, Seen
from app.db import tenant_session
from app.db_schema import (
    breakdown_review_comments,
    breakdown_reviews,
    breakdown_runs,
    process_instances,
    process_proposals,
    requirement_baselines,
    source_objects,
    source_revisions,
)
from app.idempotency import request_fingerprint, run_idempotent
from app.modules.breakdown import (
    BASE,
    EDIT,
    PROBLEM,
    _record,
    _writable,
    ensure_not_publishing,
    load_tree,
    plan_now,
)
from app.processes import approvals, proposals, runtime

router = APIRouter(tags=["breakdown"])
PROCESS = "breakdown-review"
OPEN = ("in_review", "changes_requested")


class ReviewItem(BaseModel):
    ref: str
    node_id: uuid.UUID
    kind: str
    action: Literal["create", "update", "reuse"]
    title: str
    key: str | None = None
    issue_type: str | None = None
    fields: dict[str, Any] | None = None
    changes: list[str] = []
    source_refs: list[dict[str, Any]] = []
    withheld: bool = False  # a source it was written from is hidden from the reader now (INPROOM-324)
    withheld_reason: str | None = None


class Review(BaseModel):
    id: uuid.UUID
    tree_id: uuid.UUID
    instance_id: uuid.UUID
    status: Literal["in_review", "changes_requested", "approved", "rejected"]
    submission: int  # 1, 2, ... one per submitted content
    proposal_entry: (
        int  # the INPROOM-43 proposal it is: version `proposal_version` of stage entry `proposal_entry`
    )
    proposal_version: int
    proposal_sha256: str
    submitted_by: str
    counts: dict[str, int]
    items: list[ReviewItem]
    version: int
    created_at: datetime
    updated_at: datetime


def open_review(conn: Connection, tree_id: Any, *, lock: bool = False) -> dict[str, Any] | None:
    r = breakdown_reviews.c
    stmt = select(breakdown_reviews).where(r.tree_id == tree_id, r.status.in_(OPEN))
    row = conn.execute(stmt.with_for_update() if lock else stmt).mappings().first()
    return dict(row) if row else None


def baselines_of(conn: Connection, project_id: Any, nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ids = sorted({r["baseline_id"] for n in nodes for r in n.get("source_refs") or []})
    if not ids:
        return []
    b = requirement_baselines.c
    rows = conn.execute(
        select(b.id, b.draft_id, b.revision, b.requirements).where(
            b.project_id == project_id, b.id.in_([uuid.UUID(i) for i in ids])
        )
    ).mappings()
    return [dict(r) for r in rows]


def sources_of(
    conn: Connection, project_id: Any, nodes: list[dict[str, Any]], baselines: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The uploaded document revisions the cited requirements were written from (INPROOM-329): each anchor's
    own revision, never the document's current one, so the approval binds the bytes the content came from.
    Each: {document_id, seq, title, object_id, revision_id, current_seq}; object_id and revision_id are None
    when the document or that revision is gone."""
    cited = {(r["baseline_id"], r["requirement_n"]) for n in nodes for r in n.get("source_refs") or []}
    anchors = {
        (a["document_id"], int(a["seq"]))
        for b in baselines
        for req in b["requirements"]
        if (str(b["id"]), req["n"]) in cited
        for a in req.get("anchors") or []
        if a.get("kind") == "section"
    }
    if not anchors:
        return []
    o, r = source_objects.c, source_revisions.c
    cur = source_revisions.alias("cur")
    objects = {
        x["external_id"]: dict(x)
        for x in conn.execute(
            select(o.id, o.external_id, o.title, cur.c.seq.label("current_seq"))
            .select_from(source_objects.outerjoin(cur, cur.c.id == o.current_revision_id))
            .where(
                o.project_id == project_id,
                o.source_kind == "upload",
                o.source_id == project_id,
                o.external_id.in_(sorted({d for d, _ in anchors})),
            )
        ).mappings()
    }
    revisions = {
        (x["object_id"], x["seq"]): x["id"]
        for x in conn.execute(
            select(r.id, r.object_id, r.seq).where(
                r.object_id.in_([x["id"] for x in objects.values()] or [None])
            )
        ).mappings()
    }
    out = []
    for document_id, seq in sorted(anchors):
        obj = objects.get(document_id)
        out.append(
            {
                "document_id": document_id,
                "seq": seq,
                "title": (obj or {}).get("title") or "document",
                "object_id": obj["id"] if obj else None,
                "revision_id": revisions.get((obj["id"], seq)) if obj else None,
                "current_seq": (obj or {}).get("current_seq"),
            }
        )
    return out


def changed_sources(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The cited revisions that are not their document's current one any more (INPROOM-329)."""
    return [s for s in sources if s["revision_id"] is None or s["current_seq"] != s["seq"]]


def submissions(conn: Connection, review: dict[str, Any]) -> list[dict[str, Any]]:
    """Every proposal of the review, oldest first: submission n is the n-th (INPROOM-324). Versions restart
    at each stage entry, so (entry, version) orders them."""
    pp = process_proposals.c
    stmt = (
        select(process_proposals)
        .where(pp.instance_id == review["instance_id"], pp.stage == "review")
        .order_by(pp.entry, pp.version)
    )
    return [dict(r) for r in conn.execute(stmt).mappings()]


def shown(seen: Seen, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The stored items as the reader may see them now: an item written from a hidden source keeps only what
    names it (ref, kind, action, key), never its title or payload. The stored proposal never changes."""
    out = []
    for i in items:
        reason = seen.why_not(i.get("source_refs") or [])
        if reason is None:
            out.append(i | {"withheld": False, "withheld_reason": None})
            continue
        kept = {k: i.get(k) for k in ("ref", "node_id", "kind", "action", "key", "issue_type")}
        out.append(
            kept
            | {"title": WITHHELD_TITLE, "fields": None, "changes": [], "source_refs": []}
            | {"withheld": True, "withheld_reason": reason}
        )
    return out


def review_body(conn: Connection, review: dict[str, Any], seen: Seen) -> dict[str, Any]:
    p = submissions(conn, review)[review["submission"] - 1]
    return _review(review, p, seen)


def _review(review: dict[str, Any], p: dict[str, Any], seen: Seen) -> dict[str, Any]:
    keys = ("id", "tree_id", "instance_id", "status", "submission", "proposal_entry", "proposal_version")
    return Review(
        **{k: review[k] for k in keys},
        version=review["version"],
        proposal_sha256=p["sha256"],
        submitted_by=review["submitted_by"],
        counts=p["body"]["counts"],
        items=shown(seen, p["body"]["items"]),
        created_at=review["created_at"],
        updated_at=review["updated_at"],
    ).model_dump(mode="json")


def current(
    conn: Connection, project: dict[str, Any], exclude: dict[str, Any] | None = None
) -> dict[str, Any]:
    """What a submission would be now: {tree, plan, nodes, running, body, summary, baselines,
    proposal_target}. `body` is None when the tree is empty, a run is working or the plan is blocked.
    Submitting and freshness at use (INPROOM-325) build it the same way, so an unchanged tree rebuilds the
    same body."""
    now = plan_now(conn, project, exclude)
    tree, plan, nodes = now["tree"], now["plan"], now["nodes"]
    out = now | {"running": False, "body": None, "summary": None, "baselines": [], "proposal_target": None}
    if tree is None or not nodes:
        return out
    rc = breakdown_runs.c
    out["running"] = (
        conn.execute(
            select(rc.id).where(rc.tree_id == tree["id"], rc.status.in_(("queued", "running")))
        ).first()
        is not None
    )
    if out["running"] or not plan["ready"]:
        return out
    built = payloads.build(nodes, now["target"])
    baselines = baselines_of(conn, project["id"], nodes)
    c = built["counts"]
    return out | {
        "body": {
            "tree_id": str(tree["id"]),
            "baselines": sorted(
                (
                    {"id": str(b["id"]), "draft_id": str(b["draft_id"]), "revision": b["revision"]}
                    for b in baselines
                ),
                key=lambda b: b["id"],
            ),
            "items": built["items"],
            "counts": c,
        },
        "summary": f"Breakdown: {c['create']} to create, {c['update']} to update, {c['reuse']} to reuse",
        "baselines": baselines,
        "proposal_target": {"source_id": str(now["target"]["source_id"])},
    }


def outdated(conn: Connection, project: dict[str, Any], p: dict[str, Any]) -> list[str]:
    """The breakdown's own reasons a submitted version no longer stands (INPROOM-325), beyond INPROOM-43's:
    the tree, the plan or the Jira payloads are not what was submitted any more. What this proposal's own
    runs published does not count, so publishing it never makes it stale (INPROOM-334).
    A decision about a Jira change does, even where the payload is the same: the part its own runs published
    is not compared, so a kept value or an unlinked issue would not show there (INPROOM-340)."""
    if published.removed_since(conn, project["id"], p["at"]):  # INPROOM-344
        return ["an item was removed after this version was submitted: submit it again"]
    if published.decided_since(conn, project["id"], p["at"]):
        return [
            "someone decided about a change made in Jira after this version was submitted: submit it again"
        ]
    now = current(conn, project, exclude=p)
    if now["tree"] is None or not now["nodes"]:
        return ["the tree is empty now"]
    if now["running"]:
        return ["a breakdown run is working on the tree"]
    if now["body"] is None:
        codes = sorted(
            {b["code"] for b in now["plan"]["blockers"]}
            | {b["code"] for i in now["plan"]["items"] for b in i["blockers"]}
        )
        return [f"the write plan is blocked now ({', '.join(codes)})"]
    if (
        proposals.as_stored(conn, now["body"]) != p["body"]
        or proposals.as_stored(conn, now["proposal_target"]) != p["target"]
    ):
        return ["the tree changed after this version was submitted: submit it again"]
    return []


@router.post(
    BASE + "/reviews",
    status_code=201,
    response_model=Review,
    summary="Submit the breakdown for approval as the exact Jira changes it would cause (contributors). The "
    "same content again answers 200 with the same version. Never writes to Jira",
    responses={200: {"model": Review}} | {s: PROBLEM for s in (403, 404, 409, 422)},
)
def submit_review(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    def handler(conn: Connection) -> tuple[int, dict[str, Any]]:
        access = authorize(conn, principal, request, EDIT, project_id, lock="no_key")
        _writable(access.project)
        ensure_not_publishing(conn, project_id)
        now = current(conn, access.project)
        tree, plan, nodes = now["tree"], now["plan"], now["nodes"]
        if tree is None or not nodes:
            raise conflict("EMPTY_TREE", "The tree has no Epics, Stories or Subtasks to submit")
        if now["running"]:
            raise conflict("RUN_IN_PROGRESS", "A breakdown run is still working: submit when it has finished")
        if now["body"] is None:
            blockers = plan["blockers"] + [
                b | {"ref": i["ref"], "title": i["title"]} for i in plan["items"] for b in i["blockers"]
            ]
            raise ApiError(
                409,
                "PLAN_BLOCKED",
                "Conflict",
                f"The write plan is blocked ({len(blockers)} blockers): fix them, then submit",
                blockers=blockers[:100],
            )
        body, summary, baselines = now["body"], now["summary"], now["baselines"]
        c = body["counts"]
        sources = sources_of(conn, project_id, nodes, baselines)
        if changed := changed_sources(sources):
            names = ", ".join(
                f"{s['title']} (cited revision {s['seq']}, now "
                + (f"revision {s['current_seq']})" if s["current_seq"] else "gone)")
                for s in changed
            )
            raise ApiError(
                409,
                "SOURCE_CHANGED",
                "Conflict",
                f"Documents the requirements cite changed after they were written: {names}"[:500]
                + ". Update the requirements baseline from the new revision, then regenerate the breakdown",
                sources=[
                    {k: s[k] for k in ("document_id", "title", "seq", "current_seq")} for s in changed[:100]
                ],
            )
        actor = runtime.Actor(principal, access.member_roles, getattr(request.state, "trace_id", None))
        review = open_review(conn, tree["id"], lock=True)
        if review is None:
            instance = runtime.start_reserved(conn, actor, access.project, PROCESS, "Breakdown review")
        else:
            instance = runtime.load(conn, project_id, review["instance_id"], lock=True)
        if instance["stage"] == "prepare":  # a first submission, or after changes were requested
            instance = runtime.end_stage(conn, actor, instance, "done", instance["entry"])
        p, created = proposals.submit(
            conn,
            actor,
            instance,
            summary=summary,
            body=body,
            target=now["proposal_target"],
            source_ids=[],
            revisions=[(s["object_id"], s["revision_id"]) for s in sources][: proposals.MAX_SOURCES],
            expected_entry=instance["entry"],
        )
        r = breakdown_reviews.c
        if review is None:
            review_id = conn.execute(
                insert(breakdown_reviews)
                .values(
                    tenant_id=principal.tenant_id,
                    project_id=project_id,
                    tree_id=tree["id"],
                    instance_id=instance["id"],
                    status="in_review",
                    proposal_entry=p["entry"],
                    proposal_version=p["version"],
                    submitted_by=principal.user_id,
                )
                .returning(r.id)
            ).scalar_one()
        else:
            review_id = review["id"]
            if created or review["status"] != "in_review":
                conn.execute(
                    update(breakdown_reviews)
                    .where(r.id == review_id)
                    .values(
                        status="in_review",
                        submission=r.submission + (1 if created else 0),
                        proposal_entry=p["entry"],
                        proposal_version=p["version"],
                        submitted_by=principal.user_id,
                        version=r.version + 1,
                        updated_at=func.now(),
                    )
                )
        if created:
            _record(
                conn,
                principal,
                request,
                "breakdown.review.submitted",
                project_id,
                "breakdown_review",
                review_id,
                {"proposal_version": p["version"], "sha256": p["sha256"], "counts": c},
            )
        row = dict(conn.execute(select(breakdown_reviews).where(r.id == review_id)).mappings().one())
        return (201 if created else 200), review_body(conn, row, Seen(conn, access.project))

    fingerprint = request_fingerprint("POST", (BASE + "/reviews").format(project_id=project_id), [])
    return run_idempotent(principal.tenant_id, idempotency_key, fingerprint, handler)


# ------------------------------------------------------------------------- reads (INPROOM-324)
class ReviewSummary(BaseModel):
    id: uuid.UUID
    status: Literal["in_review", "changes_requested", "approved", "rejected"]
    awaiting_decision: bool  # a submission waits on the review stage: the tree is locked (TREE_IN_REVIEW)
    submission: int
    submitted_by: str
    counts: dict[str, int]
    version: int
    created_at: datetime
    updated_at: datetime


class ReviewVote(BaseModel):
    voter: str
    decision: str
    comment: str | None
    at: datetime
    expires_at: datetime | None
    fresh: bool
    reasons: list[str]


class ReviewVersion(BaseModel):
    submission: int
    proposal_entry: int
    proposal_version: int
    sha256: str
    status: Literal["pending", "approved", "stale", "rejected", "superseded"]
    reasons: list[str]
    approvals: list[str]
    needed: int
    votes: list[ReviewVote]
    submitted_by: str
    counts: dict[str, int]
    created_at: datetime


class FieldChange(BaseModel):
    field: str
    before: Any = None
    after: Any = None


class ItemDiff(BaseModel):
    ref: str
    state: Literal["added", "removed", "changed", "unchanged", "withheld"]
    kind: str
    action: str | None
    title: str | None
    key: str | None = None
    changes: list[FieldChange]
    withheld_reason: str | None


class DiffSinceApproved(BaseModel):
    approved_review_id: uuid.UUID | None  # None: nothing was approved before, so every item is added
    approved_submission: int | None
    items: list[ItemDiff]
    counts: dict[str, int]


class DiffSincePrevious(BaseModel):
    previous_submission: int
    items: list[ItemDiff]
    counts: dict[str, int]


class RequirementDiff(BaseModel):
    draft_id: uuid.UUID
    baseline_id: uuid.UUID  # the revision the submission cites
    revision: int
    against_baseline_id: uuid.UUID
    against_revision: int
    against: Literal["last_approval", "newer_revision"]
    added: list[dict[str, Any]]
    removed: list[dict[str, Any]]
    changed: list[dict[str, Any]]
    withheld: list[dict[str, Any]]  # {n, reason}: hidden requirements, never their text
    counts: dict[str, int]


class ReviewComment(BaseModel):
    id: uuid.UUID
    submission: int
    ref: str
    text: str | None  # None when the item it is on is withheld from the reader
    withheld: bool
    author: str
    created_at: datetime


class ReviewDetail(Review):
    selected: int  # the submission shown: its items, counts and diffs
    selected_sha256: str
    versions: list[ReviewVersion]
    diff_since_approved: DiffSinceApproved
    diff_since_previous: DiffSincePrevious | None  # the submission before it in this review (AC 5)
    requirement_diff: list[RequirementDiff]
    comments: list[ReviewComment]


def _load(
    conn: Connection, project_id: uuid.UUID, review_id: uuid.UUID, *, lock: bool = False
) -> dict[str, Any]:
    r = breakdown_reviews.c
    stmt = select(breakdown_reviews).where(r.id == review_id, r.project_id == project_id)
    row = conn.execute(stmt.with_for_update() if lock else stmt).mappings().first()
    if row is None:
        raise ApiError(
            404, "REVIEW_NOT_FOUND", "Review not found", "No such breakdown review in this project"
        )
    return dict(row)


def version_status(
    conn: Connection, instance: dict[str, Any], p: dict[str, Any], n: int, last: int
) -> dict[str, Any]:
    """INPROOM-43's assessment of one submission. A later submission supersedes it, whatever its stage entry
    (versions restart at each entry, so 43's own check only sees the same entry)."""
    a = approvals.assess(conn, instance, approvals.policy_stage(conn, instance, p), p)
    if n < last and a["status"] in ("pending", "stale", "approved"):
        a = a | {"status": "superseded", "reasons": [f"submission {last} supersedes submission {n}"]}
    return a


def last_approved(conn: Connection, review: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """The newest approved review of the tree before this one, and the proposal it approved."""
    r = breakdown_reviews.c
    row = (
        conn.execute(
            select(breakdown_reviews)
            .where(
                r.tree_id == review["tree_id"],
                r.status == "approved",
                r.id != review["id"],
                r.created_at <= review["created_at"],
            )
            .order_by(r.updated_at.desc(), r.id)
            .limit(1)
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    return dict(row), submissions(conn, dict(row))[row["submission"] - 1]


def newer_review(conn: Connection, review: dict[str, Any]) -> dict[str, Any] | None:
    """The tree's newest review when it is not this one (INPROOM-328). Once a newer review exists, whatever
    its status, an older approval never counts again: only the newest review's own acceptance does."""
    r = breakdown_reviews.c
    row = (
        conn.execute(
            select(breakdown_reviews)
            .where(r.tree_id == review["tree_id"])
            .order_by(r.created_at.desc(), r.id.desc())
            .limit(1)
        )
        .mappings()
        .first()
    )
    return dict(row) if row is not None and row["id"] != review["id"] else None


def requirement_diffs(
    conn: Connection, project_id: Any, seen: Seen, body: dict[str, Any], approved: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Per cited baseline: against the revision of the same draft the last approval cited, when it differs,
    and against a newer approved revision of the draft, when there is one. Through the visibility rules."""
    before = {b["draft_id"]: b for b in (approved or {}).get("baselines") or []}
    b = requirement_baselines.c
    out = []
    for cited in body.get("baselines") or []:
        newest = (
            conn.execute(
                select(b.id, b.revision)
                .where(b.project_id == project_id, b.draft_id == uuid.UUID(cited["draft_id"]))
                .order_by(b.revision.desc())
                .limit(1)
            )
            .mappings()
            .first()
        )
        against = []
        old = before.get(cited["draft_id"])
        if old is not None and old["id"] != cited["id"]:
            against.append(("last_approval", old["id"], old["revision"]))
        if newest is not None and newest["revision"] > cited["revision"]:
            against.append(("newer_revision", str(newest["id"]), newest["revision"]))
        for why, other, revision in against:
            # Oldest first: last approval -> submitted; submitted -> newer revision.
            pair = (other, cited["id"]) if why == "last_approval" else (cited["id"], other)
            diff = review_diff.requirements(seen.baseline(pair[0]), seen.baseline(pair[1]))
            out.append(
                {
                    "draft_id": cited["draft_id"],
                    "baseline_id": cited["id"],
                    "revision": cited["revision"],
                    "against_baseline_id": other,
                    "against_revision": revision,
                    "against": why,
                }
                | diff
            )
    return out


@router.get(
    BASE + "/reviews",
    response_model=list[ReviewSummary],
    summary="The tree's breakdown reviews, newest first (readers)",
    responses={403: PROBLEM, 404: PROBLEM},
)
def list_reviews(request: Request, principal: CurrentPrincipal, project_id: uuid.UUID):
    with tenant_session(principal.tenant_id) as conn:
        authorize(conn, principal, request, "project.read", project_id)
        tree = load_tree(conn, project_id)
        if tree is None:
            return []
        r, pp, i = breakdown_reviews.c, process_proposals.c, process_instances.c
        waiting = (r.status == "in_review") & (i.stage == "review") & (i.status == "active")
        rows = conn.execute(
            select(breakdown_reviews, pp.body["counts"].label("counts"), waiting.label("awaiting_decision"))
            .join(
                process_proposals,
                (pp.instance_id == r.instance_id)
                & (pp.entry == r.proposal_entry)
                & (pp.version == r.proposal_version)
                & (pp.stage == "review"),
            )
            .join(process_instances, i.id == r.instance_id)
            .where(r.tree_id == tree["id"], r.project_id == project_id)
            .order_by(r.created_at.desc(), r.id)
        ).mappings()
        return [ReviewSummary.model_validate(dict(x)).model_dump(mode="json") for x in rows]


@router.get(
    BASE + "/reviews/{review_id}",
    response_model=ReviewDetail,
    summary="A breakdown review: every submission with its approval status, and for the chosen one (the "
    "latest by default) its exact Jira changes, what changed since the last approval, the requirement "
    "diff and the comments. Hidden-source content is withheld (readers)",
    responses={403: PROBLEM, 404: PROBLEM},
)
def get_review(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    review_id: uuid.UUID,
    version: Annotated[
        int | None, Query(ge=1, description="The submission to show; the latest by default")
    ] = None,
):
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, "project.read", project_id)
        return read_review(conn, access.project, review_id, version)


def read_review(
    conn: Connection, project: dict[str, Any], review_id: uuid.UUID, version: int | None
) -> dict[str, Any]:
    project_id = project["id"]
    review = _load(conn, project_id, review_id)
    seen = Seen(conn, project)
    instance = runtime.load(conn, project_id, review["instance_id"])
    all_ = submissions(conn, review)
    last = len(all_)
    selected = version or last
    if selected > last:
        raise ApiError(
            404, "REVIEW_VERSION_NOT_FOUND", "Submission not found", f"The review has {last} submissions"
        )
    versions = []
    for n, p in enumerate(all_, start=1):
        a = version_status(conn, instance, p, n, last)
        if n == last and a["status"] == "approved" and (newer := newer_review(conn, review)):
            why = f"a newer review of the breakdown ({newer['status'].replace('_', ' ')}) replaces it"
            a = a | {"status": "stale", "reasons": [f"approval stale: {why}"]}
        elif n == last and a["status"] == "approved" and (extra := outdated(conn, project, p)):
            a = a | {"status": "stale", "reasons": [f"approval stale: {r}" for r in extra]}
        versions.append(
            {
                "submission": n,
                "proposal_entry": p["entry"],
                "proposal_version": p["version"],
                "sha256": p["sha256"],
                "submitted_by": p["proposer"],
                "counts": p["body"]["counts"],
                "created_at": p["at"],
            }
            | {k: a[k] for k in ("status", "reasons", "approvals", "needed", "votes")}
        )
    p = all_[selected - 1]
    items = shown(seen, p["body"]["items"])
    before = last_approved(conn, review)
    old_items = shown(seen, before[1]["body"]["items"]) if before else None
    diff = review_diff.items(items, old_items)
    withheld_refs = {i["ref"] for i in items if i["withheld"]}
    c = breakdown_review_comments.c
    comments = [
        {
            "id": x["id"],
            "submission": x["proposal_version"],  # the column holds the submission number
            "ref": x["ref"],
            "text": None if x["ref"] in withheld_refs else x["text"],
            "withheld": x["ref"] in withheld_refs,
            "author": x["author"],
            "created_at": x["created_at"],
        }
        for x in conn.execute(
            select(breakdown_review_comments).where(c.review_id == review["id"]).order_by(c.created_at, c.id)
        ).mappings()
    ]
    return ReviewDetail(
        **_review(review, p, seen),
        selected=selected,
        selected_sha256=p["sha256"],
        versions=versions,
        diff_since_approved={
            "approved_review_id": before[0]["id"] if before else None,
            "approved_submission": before[0]["submission"] if before else None,
        }
        | diff,
        diff_since_previous=(
            {"previous_submission": selected - 1}
            | review_diff.items(items, shown(seen, all_[selected - 2]["body"]["items"]))
            if selected > 1
            else None
        ),
        requirement_diff=requirement_diffs(
            conn, project_id, seen, p["body"], before[1]["body"] if before else None
        ),
        comments=comments,
    ).model_dump(mode="json")


# ------------------------------------------------------------------- decisions (INPROOM-325)
APPROVE = "project.requirements.approve"  # project admins and product owners: the `requirement` scope


class ItemComment(BaseModel):
    ref: str = Field(min_length=1, max_length=100)
    text: str = Field(min_length=1, max_length=2000)


class DecisionIn(BaseModel):
    decision: Literal["accept", "reject", "request_changes"]
    # The submission decided, as the review shows it (INPROOM-327): versions restart at each stage entry, so
    # an unchanged resubmission has the same version and hash as the one before it, never the same number.
    submission: int = Field(ge=1)
    proposal_version: int = Field(ge=1)  # the INPROOM-43 version, as the review shows it ...
    proposal_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")  # ... and its hash: exactly what was reviewed
    note: str | None = Field(default=None, max_length=2000)
    comments: list[ItemComment] = Field(default=[], max_length=100)


def _denied(actor: runtime.Actor, review: dict[str, Any], reason: str) -> None:
    audit.record_denied(
        actor.principal,
        "breakdown.review.decide",
        "breakdown_review",
        str(review["id"]),
        trace_id=actor.trace_id,
        reason=reason[:500],
        project_id=review["project_id"],
    )


def approved(conn: Connection, actor: runtime.Actor, project: dict[str, Any]) -> dict[str, Any]:
    """The tree's approved review and the version it approved, only while every approval rule holds NOW
    (INPROOM-325): INPROOM-43's (latest version, hash, sources, expiry, the approvers' rights) and the
    breakdown's (the tree, the plan and the payloads are still what was approved). Only the tree's newest
    review counts (INPROOM-328): while a newer one is open, or after it was rejected, an older approval never
    does. Otherwise 409 APPROVAL_STALE with every reason, audited. Never cached: INPROOM-49 calls it before
    publishing."""
    tree = load_tree(conn, project["id"])
    r = breakdown_reviews.c
    review = (
        conn.execute(
            select(breakdown_reviews)
            .where(r.tree_id == tree["id"])
            .order_by(r.created_at.desc(), r.id.desc())
            .limit(1)
        )
        .mappings()
        .first()
        if tree
        else None
    )
    if review is not None and review["status"] != "approved":
        reason = (
            f"the newest review of the breakdown is {review['status'].replace('_', ' ')}: "
            "it needs its own acceptance"
        )
        if conn.execute(select(r.id).where(r.tree_id == tree["id"], r.status == "approved")).first():
            _denied(actor, dict(review), f"approval.require: {reason}")
            raise ApiError(
                409,
                "APPROVAL_STALE",
                "Fresh approval needed",
                f"An earlier approval no longer counts: {reason}",
                approval_status="superseded",
                reasons=[reason],
                review_id=str(review["id"]),
            )
        review = None
    if review is None:
        raise ApiError(
            409,
            "APPROVAL_STALE",
            "Fresh approval needed",
            "The breakdown has no approved review: submit it for approval",
            approval_status="missing",
            reasons=["the breakdown has no approved review"],
        )
    review = dict(review)
    instance = runtime.load(conn, project["id"], review["instance_id"])
    p = submissions(conn, review)[review["submission"] - 1]
    approvals.require(conn, actor, instance, p)
    if reasons := outdated(conn, project, p):
        _denied(actor, review, f"approval.require: {'; '.join(reasons)}")
        raise ApiError(
            409,
            "APPROVAL_STALE",
            "Fresh approval needed",
            f"Submission {review['submission']} is stale: {'; '.join(reasons)}"[:500],
            approval_status="stale",
            reasons=reasons,
        )
    return {"review": review, "proposal": p}


@router.post(
    BASE + "/reviews/{review_id}/decision",
    response_model=ReviewDetail,
    summary="Accept, reject or request changes on exactly the submission reviewed (project admins and "
    "product owners, never its submitter). A retry with the same Idempotency-Key answers the same",
    responses={s: PROBLEM for s in (403, 404, 409, 422)},
)
def decide_review(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    review_id: uuid.UUID,
    body: DecisionIn,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    def handler(conn: Connection) -> tuple[int, dict[str, Any]]:
        access = authorize(conn, principal, request, APPROVE, project_id, lock="no_key")
        _writable(access.project)
        actor = runtime.Actor(principal, access.member_roles, getattr(request.state, "trace_id", None))
        review = _load(conn, project_id, review_id, lock=True)
        instance = runtime.load(conn, project_id, review["instance_id"], lock=True)
        if review["status"] != "in_review":
            raise conflict(
                "REVIEW_SETTLED",
                f"The review is {review['status'].replace('_', ' ')}: nothing waits for a decision",
            )
        if instance["stage"] != "review" or instance["status"] != "active":
            raise conflict(
                "REVIEW_SETTLED",
                f"Submission {review['submission']} no longer waits for a decision (its review time ran "
                "out): submit the breakdown again",
            )
        p = proposals.latest(conn, instance)
        assert p is not None
        reviewed = (body.submission, body.proposal_version, body.proposal_sha256)
        if reviewed != (review["submission"], p["version"], p["sha256"]):
            reason = (
                f"submission {review['submission']} (version {p['version']}) supersedes the submission "
                f"reviewed ({body.submission})"
            )
            _denied(actor, review, reason)
            raise ApiError(
                409,
                "APPROVAL_STALE",
                "Fresh approval needed",
                f"{reason}: review it and decide again",
                approval_status="superseded",
                reasons=[reason],
                current_submission=review["submission"],
                current_version=p["version"],
                current_sha256=p["sha256"],
            )
        if principal.user_id in approvals.proposers(conn, instance, p):
            _denied(actor, review, "the submitter cannot decide their own submission")
            raise ApiError(
                403,
                policy.SELF_APPROVAL_FORBIDDEN,
                "Forbidden",
                "You submitted this version: another project admin or product owner decides it",
            )
        if body.decision != "accept" and not (body.note or "").strip():
            raise ApiError(
                422,
                "NOTE_REQUIRED",
                "Unprocessable",
                "Say why: a note is required to reject or request changes",
            )
        refs = {i["ref"] for i in p["body"]["items"]}
        if unknown := sorted({c.ref for c in body.comments} - refs):
            raise ApiError(
                422,
                "COMMENT_REF_UNKNOWN",
                "Unprocessable",
                f"Comments name items not in this version: {', '.join(unknown[:10])}",
                refs=unknown[:100],
            )
        if body.decision == "accept":
            if problems := approvals.proposal_problems(conn, instance, p):
                _denied(actor, review, "; ".join(problems))
                raise ApiError(
                    409,
                    "APPROVAL_STALE",
                    "Fresh approval needed",
                    f"This version cannot be approved: {'; '.join(problems)}"[:500] + ". Submit it again",
                    approval_status="stale",
                    reasons=problems,
                )
            if reasons := outdated(conn, access.project, p):
                _denied(actor, review, "; ".join(reasons))
                raise ApiError(
                    409,
                    "REVIEW_OUTDATED",
                    "Conflict",
                    f"This version no longer matches the breakdown: {'; '.join(reasons)}"[:500],
                    reasons=reasons,
                )
        vote = "approve" if body.decision == "accept" else "reject"
        note = (body.note or "").strip() or None
        runtime.vote(
            conn,
            actor,
            instance,
            vote,
            instance["entry"],
            note,
            proposal_version=p["version"],
            proposal_sha256=p["sha256"],
        )
        instance = runtime.load(conn, project_id, review["instance_id"], lock=True)
        status = review["status"]
        if body.decision == "accept":
            # @1 ends at `approved`; @2 goes on to `publish` (INPROOM-331)
            status = "approved" if instance["stage"] in ("approved", "publish") else "in_review"
        elif body.decision == "request_changes":
            status = "changes_requested"  # the stage went back to prepare: the tree is editable
        else:
            if instance["status"] in ("active", "held"):
                runtime.cancel(conn, actor, instance, f"rejected: {note}")
            status = "rejected"
        r = breakdown_reviews.c
        conn.execute(
            update(breakdown_reviews)
            .where(r.id == review["id"])
            .values(status=status, version=r.version + 1, updated_at=func.now())
        )
        if body.comments:
            conn.execute(
                insert(breakdown_review_comments),
                [
                    {
                        "tenant_id": principal.tenant_id,
                        "review_id": review["id"],
                        "proposal_version": review["submission"],  # the submission number
                        "ref": c.ref,
                        "text": c.text,
                        "author": principal.user_id,
                    }
                    for c in body.comments
                ],
            )
        _record(
            conn,
            principal,
            request,
            "breakdown.review.decided",
            project_id,
            "breakdown_review",
            review["id"],
            {
                "decision": body.decision,
                "submission": review["submission"],
                "proposal_version": p["version"],
                "sha256": p["sha256"],
                "comments": len(body.comments),
                "status": status,
            },
        )
        return 200, read_review(conn, access.project, review["id"], None)

    fingerprint = request_fingerprint(
        "POST",
        (BASE + "/reviews/{review_id}/decision").format(project_id=project_id, review_id=review_id),
        body.model_dump(mode="json"),
    )
    return run_idempotent(principal.tenant_id, idempotency_key, fingerprint, handler)
