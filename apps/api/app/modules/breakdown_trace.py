"""Where each requirement went and where each Jira issue came from (INPROOM-341 / story INPROOM-50).

One read: source passage (its exact revision) -> baseline requirement -> breakdown node -> the review that
approved it -> Jira issue and how that issue compares now; the same rows read backwards from a Jira key.
Everything is shown by what the reader may see NOW: a requirement citing a hidden source is named without its
text, its nodes are withheld as everywhere else, and an issue's values are left out while its Jira source is
above the project's limit. Reads never call Jira: `POST .../trace/check` queues the job that does.
"""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel
from sqlalchemy import Connection, func, select

from app.api_errors import ApiError
from app.auth import CurrentPrincipal
from app.authz import authorize
from app.breakdown import links as link_rules
from app.breakdown import published
from app.breakdown.plan import matched
from app.breakdown.seen import Seen
from app.db import tenant_session
from app.db_schema import (
    breakdown_links,
    breakdown_publish_items,
    breakdown_publish_runs,
    breakdown_reviews,
    requirement_baselines,
    sync_jobs,
)
from app.modules.breakdown import (
    BASE,
    EDIT,
    PROBLEM,
    _record,
    _writable,
    latest_run,
    load_nodes,
    load_tree,
)
from app.modules.breakdown_links import Link, hidden, link_body
from app.modules.breakdown_review import sources_of, submissions

router = APIRouter(tags=["breakdown"])
LinkState = Literal["unchecked", "in_sync", "changed", "missing", "moved", "withheld", "unlinked"]
Filter = Literal[
    "unchecked",
    "in_sync",
    "changed",
    "missing",
    "moved",
    "withheld",
    "unlinked",
    "no_node",
    "not_published",
]


class TraceCitation(BaseModel):
    """The passage a requirement was written from, and where to open it in its draft's source view."""

    kind: Literal["text", "section"]  # typed into the draft, or a section of an uploaded document
    draft_id: uuid.UUID
    title: str | None  # the document's; none for typed text
    quote: str
    paragraph: int | None
    document_id: str | None
    heading: str | None
    page: int | None
    anchor: str | None
    cited_revision: int  # of the document, or of the draft for typed text
    current_revision: int | None  # of the document; none: typed text, or the document or revision is gone
    changed: bool  # the document is not the cited revision any more


class RequirementRef(BaseModel):
    baseline_id: uuid.UUID
    requirement_n: int


class TraceRequirement(RequirementRef):
    kind: str | None
    text: str | None
    citations: list[TraceCitation]
    node_ids: list[uuid.UUID]
    withheld: bool
    reason: str | None


class ApprovedBy(BaseModel):
    review_id: uuid.UUID
    submission: int
    publish_run_id: uuid.UUID


class TraceNode(BaseModel):
    id: uuid.UUID
    ref: str
    kind: str
    title: str
    version: int
    parent_id: uuid.UUID | None
    requirements: list[RequirementRef]
    withheld: bool
    withheld_reason: str | None
    jira_key: str | None  # the issue it is now
    jira_url: str | None
    approved_by: ApprovedBy | None
    link: Link | None


class TraceBaseline(BaseModel):
    id: uuid.UUID
    draft_id: uuid.UUID
    revision: int
    approved_at: datetime
    newest: bool  # of its draft, among those the breakdown uses: gaps are counted on these only


class TraceCoverage(BaseModel):
    requirements: int
    withheld: int  # not judged: the reader may not see them
    without_node: list[RequirementRef]
    not_published: list[RequirementRef]  # with a Story or Subtask, none of them in Jira


class BreakdownTrace(BaseModel):
    baselines: list[TraceBaseline]
    requirements: list[TraceRequirement]
    nodes: list[TraceNode]  # those of the requirements on this page
    without_requirement: list[TraceNode]  # on the first page only
    coverage: TraceCoverage
    states: dict[str, int]  # links by state, over the whole tree
    checked_at: datetime | None  # the oldest check among the links: everything is at least this fresh
    checking: bool  # a check is queued or running
    next_cursor: str | None


class CheckQueued(BaseModel):
    queued: bool  # false: nothing of this breakdown is in Jira


def _baselines(conn: Connection, project_id: Any, tree: Any, nodes: list[dict[str, Any]]) -> list[dict]:
    ids = {r["baseline_id"] for n in nodes for r in n["source_refs"] or []}
    run = latest_run(conn, tree["id"] if tree else None)
    if run and run["baseline_id"]:
        ids.add(str(run["baseline_id"]))
    b = requirement_baselines.c
    stmt = select(b.id, b.draft_id, b.revision, b.requirements, b.approved_at).where(
        b.project_id == project_id, b.id.in_([uuid.UUID(str(i)) for i in ids])
    )
    rows = [dict(r) for r in conn.execute(stmt.order_by(b.approved_at, b.id)).mappings()] if ids else []
    newest: dict[Any, int] = {}
    for r in rows:
        newest[r["draft_id"]] = max(newest.get(r["draft_id"], 0), r["revision"])
    return [r | {"newest": r["revision"] == newest[r["draft_id"]]} for r in rows]


def _approvals(conn: Connection, nodes: list[dict[str, Any]]) -> dict[Any, dict[str, Any]]:
    """{node id: the last approval that published its current issue, and the issue's address}."""
    ids = [n["id"] for n in nodes if n["published_key"]]
    if not ids:
        return {}
    i, r = breakdown_publish_items.c, breakdown_publish_runs.c
    stmt = (
        select(i.node_id, i.jira_key, i.link, r.id, r.review_id, r.proposal_entry, r.proposal_version)
        .select_from(breakdown_publish_items.join(breakdown_publish_runs, r.id == i.run_id))
        .where(i.node_id.in_(ids), i.state == "done")
        .order_by(i.updated_at, i.id)
    )
    keys = {n["id"]: n["published_key"] for n in nodes}
    rows = {x["node_id"]: x for x in conn.execute(stmt).mappings() if x["jira_key"] == keys[x["node_id"]]}
    numbers: dict[Any, int] = {}
    rv = breakdown_reviews.c
    used = {x["review_id"] for x in rows.values()}
    for review in conn.execute(select(rv.id, rv.instance_id).where(rv.id.in_(used))).mappings():
        for n, p in enumerate(submissions(conn, dict(review)), start=1):
            numbers[(review["id"], p["entry"], p["version"])] = n
    return {
        node_id: {
            "url": x["link"],
            "approved_by": {
                "review_id": x["review_id"],
                "submission": numbers[(x["review_id"], x["proposal_entry"], x["proposal_version"])],
                "publish_run_id": x["id"],
            },
        }
        for node_id, x in rows.items()
    }


def _cursor(value: str | None, refs: list[tuple[str, int]]) -> int:
    """Where the page starts: after the requirement the cursor names."""
    if value is None:
        return 0
    baseline, _, n = value.partition(":")
    if not n.isdecimal() or (baseline, int(n)) not in refs:
        raise ApiError(400, "INVALID_CURSOR", "Invalid cursor", "cursor names no requirement of this trace")
    return refs.index((baseline, int(n))) + 1


@router.get(
    BASE + "/trace",
    response_model=BreakdownTrace,
    summary="Trace each requirement from its source passage to its nodes and Jira issues, or back from a "
    "Jira key, with coverage gaps and what changed in Jira. Shows only what the reader may see now",
    responses={s: PROBLEM for s in (400, 403, 404, 422)},
)
def get_trace(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    baseline_id: uuid.UUID | None = None,
    requirement: Annotated[int | None, Query(ge=1)] = None,
    jira_key: Annotated[str | None, Query(max_length=64)] = None,
    state: Filter | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(max_length=64)] = None,
):
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, "project.read", project_id)
        project = access.project
        tree = load_tree(conn, project_id)
        nodes = load_nodes(conn, tree["id"] if tree else None)
        seen = Seen(conn, project)
        baselines = _baselines(conn, project_id, tree, nodes)
        li = breakdown_links.c
        found = conn.execute(select(breakdown_links).where(li.node_id.in_([n["id"] for n in nodes])))
        links = {x["node_id"]: dict(x) for x in found.mappings()}
        known = published.issued(conn, nodes)
        approvals = _approvals(conn, nodes)

        shown: dict[Any, dict[str, Any]] = {}
        for n in nodes:
            link, about = links.get(n["id"]), approvals.get(n["id"], {})
            body = seen.node(n, n["field_origins"] or {})
            shown[n["id"]] = {
                **{k: body[k] for k in ("id", "ref", "kind", "title", "version", "parent_id")},
                **{k: body[k] for k in ("withheld", "withheld_reason")},
                "requirements": [
                    {"baseline_id": r["baseline_id"], "requirement_n": r["requirement_n"]}
                    for r in n["source_refs"] or []
                ],
                "jira_key": n["published_key"] or (n["jira_key"] if matched(n) else None),
                "jira_url": about.get("url"),
                "approved_by": about.get("approved_by"),
                "link": link and link_body(n, link, known.get(n["id"]), hidden(conn, project, n, link, seen)),
            }

        by_ref: dict[tuple[str, int], list[Any]] = {}
        for n in nodes:
            for r in n["source_refs"] or []:
                by_ref.setdefault((str(r["baseline_id"]), r["requirement_n"]), []).append(n["id"])

        def delivers(ref: tuple[str, int]) -> list[dict[str, Any]]:  # an Epic groups; it covers nothing
            return [shown[i] for i in by_ref.get(ref, []) if shown[i]["kind"] != "epic"]

        rows, gaps = [], {"requirements": 0, "withheld": 0, "without_node": [], "not_published": []}
        for b in baselines:
            _, concealed = seen.baseline(b["id"])
            for r in b["requirements"]:
                ref = (str(b["id"]), r["n"])
                if not b["newest"] and ref not in by_ref:  # a newer baseline of the draft replaced it
                    continue
                rows.append((ref, r, concealed.get(r["n"])))
                if not b["newest"]:
                    continue
                gaps["requirements"] += 1
                name = {"baseline_id": b["id"], "requirement_n": r["n"]}
                if r["n"] in concealed:
                    gaps["withheld"] += 1
                elif not delivers(ref):
                    gaps["without_node"].append(name)
                elif not any(x["jira_key"] for x in delivers(ref)):
                    gaps["not_published"].append(name)

        def fits(ref: tuple[str, int]) -> bool:
            mine = [shown[i] for i in by_ref.get(ref, [])]
            if baseline_id and ref[0] != str(baseline_id) or requirement and ref[1] != requirement:
                return False
            if jira_key and not any((x["jira_key"] or "").upper() == jira_key.strip().upper() for x in mine):
                return False
            if state == "no_node":
                return not delivers(ref)
            if state == "not_published":
                return bool(delivers(ref)) and not any(x["jira_key"] for x in delivers(ref))
            return state is None or any(x["link"] and x["link"]["state"] == state for x in mine)

        rows = [x for x in rows if fits(x[0])]
        start = _cursor(cursor, [x[0] for x in rows])
        page = rows[start : start + limit]
        visible = [(ref, r) for ref, r, why in page if why is None]
        wanted = [{"source_refs": [{"baseline_id": b, "requirement_n": n} for (b, n), _ in visible]}]
        cited = {(s["document_id"], s["seq"]): s for s in sources_of(conn, project_id, wanted, baselines)}

        drafts = {str(b["id"]): b["draft_id"] for b in baselines}

        def citation(baseline: str, a: dict[str, Any]) -> dict[str, Any]:
            out = {"draft_id": drafts[baseline], "kind": a["kind"], "quote": a.get("quote") or ""}
            where = {k: a.get(k) for k in ("paragraph", "document_id", "heading", "page", "anchor")}
            if a["kind"] == "text":  # every revision of a draft's text is kept
                text = {"title": None, "cited_revision": a["revision"], "current_revision": None}
                return out | where | text | {"changed": False}
            s = cited[(a["document_id"], int(a["seq"]))]
            return (
                out
                | where
                | {
                    "title": s["title"],
                    "cited_revision": s["seq"],
                    "current_revision": s["current_seq"],
                    "changed": s["revision_id"] is None or s["current_seq"] != s["seq"],
                }
            )

        requirements = [
            {
                "baseline_id": ref[0],
                "requirement_n": ref[1],
                "kind": None if why else r["kind"],
                "text": None if why else r["text"],
                "citations": []
                if why
                else [
                    citation(ref[0], a)
                    for a in r.get("anchors") or []
                    if a.get("kind") in ("text", "section")
                ],
                "node_ids": by_ref.get(ref, []),
                "withheld": why is not None,
                "reason": why,
            }
            for ref, r, why in page
        ]
        on_page = {i for x in requirements for i in x["node_ids"]}
        filtered = baseline_id or requirement
        loose = [
            x
            for x in shown.values()
            if not x["requirements"]
            and start == 0
            and not filtered
            and (not jira_key or (x["jira_key"] or "").upper() == jira_key.strip().upper())
            and (state is None or (x["link"] or {}).get("state") == state)
        ]
        counted: dict[str, int] = {}
        for x in links.values():
            counted[x["state"]] = counted.get(x["state"], 0) + 1
        live = [x["checked_at"] for x in links.values() if x["state"] != "unlinked"]
        sj = sync_jobs.c
        checking = (
            tree is not None
            and conn.execute(
                select(func.count())
                .select_from(sync_jobs)
                .where(
                    sj.source_kind == link_rules.KIND,
                    sj.source_id == tree["id"],
                    sj.status.in_(("QUEUED", "RUNNING")),
                )
            ).scalar_one()
        )
        last = page[-1][0] if len(rows) > start + limit else None
        return {
            "baselines": baselines,
            "requirements": requirements,
            "nodes": [x for i, x in shown.items() if i in on_page],
            "without_requirement": loose,
            "coverage": gaps,
            "states": counted,
            "checked_at": min(live) if live and all(live) else None,
            "checking": bool(checking),
            "next_cursor": f"{last[0]}:{last[1]}" if last else None,
        }


@router.post(
    BASE + "/trace/check",
    status_code=202,
    response_model=CheckQueued,
    summary="Ask for every published node to be compared with its Jira issue now. Joins a check already "
    "queued. Never writes to Jira. Contributors",
    responses={s: PROBLEM for s in (403, 404, 409)},
)
def check_trace(request: Request, principal: CurrentPrincipal, project_id: uuid.UUID):
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, EDIT, project_id, lock="no_key")
        _writable(access.project)
        tree = load_tree(conn, project_id)
        nodes = load_nodes(conn, tree["id"] if tree else None)
        queued = any(n["published_key"] for n in nodes) and link_rules.enqueue_all(
            conn, principal.tenant_id, project_id
        )
        if queued:
            _record(
                conn, principal, request, "breakdown.link.check_asked", project_id, "project", project_id, {}
            )
        return {"queued": queued}
