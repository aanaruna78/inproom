"""The breakdown draft tree (INPROOM-313 / story INPROOM-47, agreed 2026-12-14).

A project has one draft tree of Epics, Stories and Subtasks. People create and edit nodes here; generation
(INPROOM-314) proposes more, and MIGRATION matching (INPROOM-315) links nodes to existing Jira issues. Every
change of a node is an immutable revision. Each node is checked against the target Jira project's discovered
schema (issue types and the fields its create screen requires), and the write-plan preview says what
publishing (INPROOM-49) would do and what blocks it. Nothing here writes to Jira.

Permissions: `project.requirements.edit` (project admin, product owner, tech lead, developer) changes the
tree; `project.read` reads it.
"""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Header, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Connection, func, insert, select, text, update

from app import audit
from app.api_errors import ApiError, conflict, unprocessable
from app.auth import CurrentPrincipal, Principal
from app.authz import authorize
from app.breakdown import plan as write_plan
from app.breakdown.contract import CHILD_OF, NodeFields
from app.breakdown.seen import Seen
from app.breakdown.validate import validate
from app.db import tenant_session
from app.db_schema import (
    breakdown_links,
    breakdown_node_revisions,
    breakdown_nodes,
    breakdown_runs,
    breakdown_suggestions,
    breakdown_trees,
    jira_schema_snapshots,
    migration_plans,
    outbox_events,
    project_jira_sources,
)
from app.idempotency import request_fingerprint, run_idempotent
from app.modules.jira_sources import _write_mode
from app.modules.settings import parse_if_match

router = APIRouter(tags=["breakdown"])
PROBLEM = {"description": "problem+json"}
BASE = "/v1/projects/{project_id}/breakdown"
EDIT = "project.requirements.edit"


# ---------------------------------------------------------------- models


class NodeCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["epic", "story", "subtask"]
    parent_id: uuid.UUID | None = None
    title: str = Field(min_length=1, max_length=300)
    description: str = Field(default="", max_length=20_000)


class NodeUpdate(BaseModel):
    """Only the keys sent change; a field sent as null is cleared. Every field sent becomes a human field."""

    model_config = ConfigDict(extra="forbid")
    title: str | None = Field(default=None, min_length=1, max_length=300)
    fields: NodeFields | None = None


class TargetUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    jira_source_id: uuid.UUID | None


class Finding(BaseModel):
    code: str
    detail: str
    field: str | None = None


class Node(BaseModel):
    id: uuid.UUID
    parent_id: uuid.UUID | None
    kind: Literal["epic", "story", "subtask"]
    ref: str
    position: int
    origin: Literal["user", "ai", "imported"]
    title: str
    fields: dict[str, Any]
    field_origins: dict[str, Literal["user", "ai"]]
    original_description: str
    source_refs: list[dict[str, Any]]
    model: dict[str, Any] | None
    match: dict[str, Any] | None
    jira_key: str | None
    validation: list[Finding]
    revision: int
    version: int
    created_by: str
    created_at: datetime
    updated_by: str
    updated_at: datetime
    withheld: bool = False  # INPROOM-314: written from a source the reader may no longer see
    withheld_reason: str | None = None
    published_key: str | None = None  # INPROOM-331: the Jira issue it was published as
    published_at: datetime | None = None
    link_state: str | None = None  # INPROOM-342: how it compares with that issue (in the tree read only)


class Suggestion(BaseModel):
    """A proposed child node or a field patch from a generation run (INPROOM-314)."""

    id: uuid.UUID
    run_id: uuid.UUID
    kind: Literal["child", "patch"]
    node_id: uuid.UUID | None  # patch: the node; child: its parent node (None under a suggested parent)
    parent_suggestion_id: uuid.UUID | None
    position: int
    payload: dict[str, Any]
    match: dict[str, Any] | None
    state: str
    stale: bool  # a patch made against an older version of its node
    version: int
    withheld: bool = False
    withheld_reason: str | None = None


class Run(BaseModel):
    id: uuid.UUID
    action: str
    node_id: uuid.UUID | None
    baseline_id: uuid.UUID | None
    options: dict[str, Any]
    status: Literal["queued", "running", "succeeded", "failed"]
    progress: dict[str, Any]
    error: dict[str, Any] | None
    calls: list[dict[str, Any]]
    requested_by: str
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class Coverage(BaseModel):
    baseline_id: uuid.UUID
    requirements: list[dict[str, Any]]  # {n, kind, text, covered, node_ids}
    excluded: list[dict[str, Any]]  # {n, reason}: left out, their sources are hidden


class Target(BaseModel):
    jira_source_id: uuid.UUID
    jira_key: str
    name: str
    status: str
    schema_version: int | None  # the source's current schema snapshot
    pinned_schema_version: int | None  # the version the tree was last checked against


class Tree(BaseModel):
    id: uuid.UUID | None  # None until the first change
    project_id: uuid.UUID
    mode: Literal["NEW", "MIGRATION"]
    version: int  # If-Match for PUT target; 0 before the tree exists
    target: Target | None
    nodes: list[Node]  # in tree order: each Epic, then its Stories, each followed by its Subtasks
    node_count: int = 0  # INPROOM-348: how many items the tree has, also when `nodes` is left out
    suggestions: list[Suggestion] = []  # pending, in run order (INPROOM-314)
    latest_run: Run | None = None
    coverage: Coverage | None = None  # of the latest run's baseline


class NodeRevision(BaseModel):
    n: int
    parent_id: uuid.UUID | None
    title: str
    fields: dict[str, Any]
    field_origins: dict[str, str]
    match: dict[str, Any] | None
    cause: str
    position: int | None = None  # INPROOM-345: its place among its siblings; null before migration 0055
    created_by: str
    created_at: datetime
    withheld: bool = False  # INPROOM-317: the node was written from a source the reader may no longer see
    withheld_reason: str | None = None


class PlanItem(BaseModel):
    node_id: uuid.UUID
    ref: str
    kind: str
    title: str
    action: Literal["create", "update", "reuse"]
    issue_type: str | None
    parent_ref: str | None
    parent_jira_key: str | None = None  # INPROOM-315: the parent reuses or updates this Jira issue
    jira_key: str | None
    blockers: list[Finding]


class WritePlan(BaseModel):
    ready: bool
    blockers: list[Finding]
    counts: dict[str, int]
    items: list[PlanItem]
    schema_version: int | None
    jira_writes: int


# ---------------------------------------------------------------- reading


def load_tree(conn: Connection, project_id: uuid.UUID, *, lock: bool = False) -> dict[str, Any] | None:
    stmt = select(breakdown_trees).where(breakdown_trees.c.project_id == project_id)
    row = conn.execute(stmt.with_for_update() if lock else stmt).mappings().first()
    return dict(row) if row else None


def default_source(conn: Connection, project: dict[str, Any]) -> uuid.UUID | None:
    """MIGRATION: the migration plan's Jira source. Otherwise the project's only linked Jira source."""
    if project["mode"] == "MIGRATION":
        found = conn.execute(
            select(migration_plans.c.jira_source_id).where(migration_plans.c.project_id == project["id"])
        ).scalar()
        if found:
            return found
    ids = list(
        conn.execute(
            select(project_jira_sources.c.id)
            .where(project_jira_sources.c.project_id == project["id"])
            .limit(2)
        ).scalars()
    )
    return ids[0] if len(ids) == 1 else None


def target_of(
    conn: Connection, project: dict[str, Any], source_id: uuid.UUID | None
) -> dict[str, Any] | None:
    """What validation and the plan need about the target: the source, its current schema snapshot, its
    effective issue type mapping, capabilities and the project's Jira write mode."""
    if source_id is None:
        return None
    s = project_jira_sources.c
    source = (
        conn.execute(select(project_jira_sources).where(s.id == source_id, s.project_id == project["id"]))
        .mappings()
        .first()
    )
    if source is None:
        return None
    snap = conn.execute(
        select(jira_schema_snapshots.c.schema).where(
            jira_schema_snapshots.c.source_id == source_id,
            jira_schema_snapshots.c.version == source["snapshot_version"],
        )
    ).scalar()
    return {
        "source_id": source["id"],
        "jira_key": source["jira_key"],
        "name": source["name"],
        "status": source["status"],
        "pause_cause": source["pause_cause"],
        "capabilities": source["capabilities"] or {},
        "mapping": (source["mapping"] or {}).get("issue_types") or {},
        "schema": snap,
        "schema_version": source["snapshot_version"] if snap else None,
        "write_mode": _write_mode(conn, project["tenant_id"], project["id"]),
    }


def ordered(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Tree order: each parent before its children, siblings by position then creation."""
    children: dict[Any, list[dict[str, Any]]] = {}
    for n in nodes:
        children.setdefault(n["parent_id"], []).append(n)
    out: list[dict[str, Any]] = []

    def walk(parent: Any) -> None:
        for n in sorted(
            children.get(parent, []), key=lambda n: (n["position"], n["created_at"], str(n["id"]))
        ):
            out.append(n)
            walk(n["id"])

    walk(None)
    return out


def load_nodes(conn: Connection, tree_id: uuid.UUID | None) -> list[dict[str, Any]]:
    if tree_id is None:
        return []
    n = breakdown_nodes.c
    stmt = select(breakdown_nodes).where(n.tree_id == tree_id, n.removed_at.is_(None))
    rows = conn.execute(stmt).mappings()
    return ordered([dict(r) for r in rows])


def node_body(row: dict[str, Any], target: dict[str, Any] | None, seen: Seen | None = None) -> dict[str, Any]:
    body = {k: row[k] for k in Node.model_fields if k in row}
    body["validation"] = validate(row["kind"], row["fields"] or {}, target)
    if seen is not None:
        body = seen.node(body, row["field_origins"] or {})
        if "match" in body:
            body["match"] = seen.match(body["match"])
    return Node(**body).model_dump(mode="json")


def suggestion_body(row: dict[str, Any], nodes: dict[Any, dict[str, Any]], seen: Seen) -> dict[str, Any]:
    payload, reason = seen.payload(row["payload"])
    node = nodes.get(row["node_id"])
    stale = row["kind"] == "patch" and node is not None and node["version"] != row["based_on_version"]
    body = {k: row[k] for k in Suggestion.model_fields if k in row}
    body |= {"payload": payload, "stale": stale, "withheld": reason is not None, "withheld_reason": reason}
    if "match" in body:
        body["match"] = seen.match(body["match"])
    return Suggestion(**body).model_dump(mode="json")


def parent_first(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Suggestions in reading order: each proposed parent before its proposed children."""
    ids = {r["id"] for r in rows}
    children: dict[Any, list[dict[str, Any]]] = {}
    for r in rows:
        parent = r["parent_suggestion_id"] if r["parent_suggestion_id"] in ids else None
        children.setdefault(parent, []).append(r)
    out: list[dict[str, Any]] = []

    def walk(parent: Any) -> None:
        for r in sorted(
            children.get(parent, []),
            key=lambda r: (r["created_at"], r["kind"] != "patch", r["position"], str(r["id"])),
        ):
            out.append(r)
            walk(r["id"])

    walk(None)
    return out


def latest_run(conn: Connection, tree_id: uuid.UUID | None) -> dict[str, Any] | None:
    if tree_id is None:
        return None
    r = breakdown_runs.c
    row = (
        conn.execute(
            select(breakdown_runs).where(r.tree_id == tree_id).order_by(r.created_at.desc()).limit(1)
        )
        .mappings()
        .first()
    )
    return dict(row) if row else None


def coverage(seen: Seen, baseline_id: Any, nodes: list[dict[str, Any]]) -> dict[str, Any]:
    visible, hidden = seen.baseline(baseline_id)
    by_n: dict[int, list[str]] = {}
    for n in nodes:
        if n["kind"] == "epic":  # an Epic groups; its Stories and Subtasks deliver
            continue
        for ref in n["source_refs"] or []:
            if str(ref["baseline_id"]) == str(baseline_id):
                by_n.setdefault(ref["requirement_n"], []).append(str(n["id"]))
    return {
        "baseline_id": baseline_id,
        "requirements": [r | {"covered": r["n"] in by_n, "node_ids": by_n.get(r["n"], [])} for r in visible],
        "excluded": [{"n": n, "reason": why} for n, why in sorted(hidden.items())],
    }


def tree_body(conn: Connection, project: dict[str, Any], *, include_nodes: bool = True) -> dict[str, Any]:
    """Without the nodes (INPROOM-348), only what coverage and suggestions need is read: id, kind, sources and
    version, no titles or fields."""
    tree = load_tree(conn, project["id"])
    source_id = tree["jira_source_id"] if tree else default_source(conn, project)
    target = target_of(conn, project, source_id)
    seen = Seen(conn, project)
    if include_nodes or tree is None:
        nodes = load_nodes(conn, tree["id"] if tree else None)
    else:
        n = breakdown_nodes.c
        slim = select(n.id, n.kind, n.source_refs, n.version).where(
            n.tree_id == tree["id"], n.removed_at.is_(None)
        )
        nodes = [dict(r) for r in conn.execute(slim).mappings()]
    s = breakdown_suggestions.c
    pending = (
        conn.execute(
            select(breakdown_suggestions)
            .where(s.tree_id == tree["id"], s.state == "pending")
            .order_by(s.created_at, s.position, s.id)
        ).mappings()
        if tree
        else []
    )
    run = latest_run(conn, tree["id"] if tree else None)
    by_id = {n["id"]: n for n in nodes}
    li = breakdown_links.c
    states = {  # INPROOM-342: how each published node compares with its Jira issue
        x.node_id: x.state
        for x in conn.execute(
            select(li.node_id, li.state).where(li.node_id.in_(list(by_id) if include_nodes else []))
        )
    }
    return {
        "id": tree["id"] if tree else None,
        "project_id": project["id"],
        "mode": project["mode"],
        "version": tree["version"] if tree else 0,
        "target": None
        if target is None
        else {
            "jira_source_id": target["source_id"],
            "jira_key": target["jira_key"],
            "name": target["name"],
            "status": target["status"],
            "schema_version": target["schema_version"],
            "pinned_schema_version": tree["schema_version"] if tree else None,
        },
        "nodes": [node_body(n | {"link_state": states.get(n["id"])}, target, seen) for n in nodes]
        if include_nodes
        else [],
        "node_count": len(nodes),
        "suggestions": [suggestion_body(r, by_id, seen) for r in parent_first([dict(r) for r in pending])],
        "latest_run": {k: run[k] for k in Run.model_fields} if run else None,
        "coverage": coverage(seen, run["baseline_id"], nodes) if run and run["baseline_id"] else None,
    }


def load_node(
    conn: Connection, project_id: uuid.UUID, node_id: uuid.UUID, *, lock: bool = False, removed: bool = False
) -> dict:
    """A node of the tree; `removed` finds one that was removed too, for its history (INPROOM-344)."""
    n = breakdown_nodes.c
    stmt = select(breakdown_nodes).where(n.project_id == project_id, n.id == node_id)
    if not removed:
        stmt = stmt.where(n.removed_at.is_(None))
    row = conn.execute(stmt.with_for_update() if lock else stmt).mappings().first()
    if row is None:
        raise ApiError(404, "BREAKDOWN_NODE_NOT_FOUND", "Not found", "No such breakdown node here")
    return dict(row)


# ---------------------------------------------------------------- writing


def _writable(project: dict[str, Any]) -> None:
    if project["status"] == "ARCHIVED":
        raise conflict("PROJECT_ARCHIVED", "Archived projects are read-only; restore the project first")


def ensure_editable(conn: Connection, project_id: uuid.UUID) -> None:
    """The tree is locked while a submitted version awaits a decision (INPROOM-323 / story INPROOM-48): the
    review's instance waits on its `review` stage. A decision, or a timeout back to `prepare`, unlocks it."""
    from app.db_schema import breakdown_reviews, breakdown_trees, process_instances

    r, i, t = breakdown_reviews.c, process_instances.c, breakdown_trees.c
    review = conn.execute(
        select(r.id, r.submission)
        .select_from(
            breakdown_reviews.join(process_instances, i.id == r.instance_id).join(
                breakdown_trees, t.id == r.tree_id
            )
        )
        .where(t.project_id == project_id, r.status == "in_review", i.stage == "review", i.status == "active")
    ).first()
    if review is not None:
        raise ApiError(
            409,
            "TREE_IN_REVIEW",
            "Conflict",
            f"Submission {review.submission} of this breakdown is in review: it cannot change until it is "
            "decided (accepted, rejected, or changes requested)",
            review_id=str(review.id),
        )
    ensure_not_publishing(conn, project_id)


def ensure_not_publishing(conn: Connection, project_id: uuid.UUID) -> None:
    """INPROOM-331: nothing changes the tree, or submits it again, while it is being published."""
    from app.db_schema import breakdown_publish_runs

    pr = breakdown_publish_runs.c
    run = conn.execute(
        select(pr.id).where(pr.project_id == project_id, pr.status.in_(("running", "waiting", "held")))
    ).first()
    if run is not None:
        raise ApiError(
            409,
            "PUBLISH_IN_PROGRESS",
            "Conflict",
            "The breakdown is being published to Jira: it cannot change until the run finishes or stops",
            run_id=str(run.id),
        )


def _record(conn, principal, request: Request, action: str, project_id, target_type, target_id, payload):
    audit.record(
        conn,
        principal,
        action,
        target_type,
        str(target_id),
        trace_id=getattr(request.state, "trace_id", None),
        payload=payload,
        project_id=project_id,
    )


def ensure_tree(conn: Connection, principal: Principal, project: dict[str, Any]) -> dict[str, Any]:
    """The project's tree, created on first change with the default target pinned to its current schema.
    Callers hold the project row lock, so two first changes cannot both create it."""
    tree = load_tree(conn, project["id"], lock=True)
    if tree is not None:
        return tree
    source_id = default_source(conn, project)
    target = target_of(conn, project, source_id)
    conn.execute(
        insert(breakdown_trees).values(
            tenant_id=principal.tenant_id,
            project_id=project["id"],
            jira_source_id=source_id,
            schema_version=target["schema_version"] if target else None,
            created_by=principal.user_id,
            updated_by=principal.user_id,
        )
    )
    return load_tree(conn, project["id"], lock=True)  # type: ignore[return-value]


def write_revision(conn: Connection, principal: Principal, node: dict[str, Any], cause: str) -> None:
    """Call after the node row is written: the revision takes the stored version and position (INPROOM-345),
    and the change joins the transaction's draft change event."""
    n = breakdown_nodes.c
    stored = select(n.version, n.position).where(n.id == node["id"]).subquery()
    conn.execute(
        insert(breakdown_node_revisions).values(
            tenant_id=node["tenant_id"],
            node_id=node["id"],
            n=node["revision"],
            parent_id=node["parent_id"],
            title=node["title"],
            fields=node["fields"],
            field_origins=node["field_origins"],
            match=node["match"],
            cause=cause,
            node_version=select(stored.c.version).scalar_subquery(),
            position=select(stored.c.position).scalar_subquery(),
            created_by=principal.user_id,
        )
    )
    draft_changed(conn, node, cause)


CHANGED = "inproom.breakdown_changed"  # transaction-local: this transaction's event


def draft_changed(conn: Connection, node: dict[str, Any], cause: str) -> None:
    """One outbox event `breakdown.changed` {project_id, node_ids, causes} per transaction that changes the
    tree (INPROOM-345), however many nodes it changes. Nothing consumes it yet; it is the hook for others."""
    o = outbox_events.c
    event = conn.execute(text("SELECT current_setting(:k, true)"), {"k": CHANGED}).scalar()
    payload = conn.execute(select(o.payload).where(o.id == uuid.UUID(event))).scalar() if event else None
    if payload is not None and payload["project_id"] == str(node["project_id"]):
        ids = payload["node_ids"] + ([str(node["id"])] if str(node["id"]) not in payload["node_ids"] else [])
        causes = sorted({*payload["causes"], cause})
        changed = payload | {"node_ids": ids, "causes": causes}
        conn.execute(update(outbox_events).where(o.id == uuid.UUID(event)).values(payload=changed))
        return
    created = conn.execute(
        insert(outbox_events)
        .values(
            tenant_id=node["tenant_id"],
            type="breakdown.changed",
            payload={"project_id": str(node["project_id"]), "node_ids": [str(node["id"])], "causes": [cause]},
        )
        .returning(o.id)
    ).scalar_one()
    conn.execute(text("SELECT set_config(:k, :v, true)"), {"k": CHANGED, "v": str(created)})


def check_parent(
    conn: Connection, project_id: uuid.UUID, tree_id: uuid.UUID, kind: str, parent_id
) -> dict | None:
    """An Epic sits under the project; a Story under an Epic; a Subtask under a Story (Jira's native child,
    never a sibling Task). A parent in another project or tree is not found."""
    wanted = CHILD_OF[kind]
    if parent_id is None:
        if wanted is None:
            return None
        raise unprocessable("INVALID_PARENT", f"A {kind} needs a {wanted} as its parent")
    parent = load_node(conn, project_id, parent_id)
    if parent["tree_id"] != tree_id:
        raise ApiError(404, "BREAKDOWN_NODE_NOT_FOUND", "Not found", "No such breakdown node here")
    if wanted is None or parent["kind"] != wanted:
        expected = f"a {wanted}" if wanted else "the project itself"
        raise unprocessable(
            "INVALID_PARENT", f"A {kind} cannot sit under a {parent['kind']}; its parent must be {expected}"
        )
    return parent


def _stale(row: dict[str, Any], expected: int, target: dict[str, Any] | None, seen: Seen) -> None:
    """412 with the node as the reader may see it now, and what changed since the reader's version
    (INPROOM-347): `changed` [{field, was, now}] and `changed_by`; null when that version is not on record."""
    if row["version"] != expected:
        changed, by = changes_since(seen, row, expected)
        raise ApiError(
            412,
            "PRECONDITION_FAILED",
            "Precondition failed",
            f"The node was changed meanwhile; it is at version {row['version']}. Compare and retry",
            current=node_body(row, target, seen),
            changed=changed,
            changed_by=by,
        )


def changes_since(
    seen: Seen, row: dict[str, Any], expected: int
) -> tuple[list[dict[str, Any]] | None, list[str]]:
    """The fields that differ between the newest revision at or before `expected` and the node now. Values a
    reader may not see (a withheld node's title and AI-written fields) are named without their values."""
    r = breakdown_node_revisions.c
    revisions = seen.conn.execute(
        select(breakdown_node_revisions)
        .where(r.node_id == row["id"], r.node_version.is_not(None), r.node_version <= expected)
        .order_by(r.n.desc())
        .limit(1)
    ).mappings()
    base = next(iter(revisions), None)
    if base is None or expected > row["version"]:
        return None, []
    by = sorted(
        set(seen.conn.execute(select(r.created_by).where(r.node_id == row["id"], r.n > base["n"])).scalars())
    )
    withheld = bool(seen.why_not(row["source_refs"]))
    origins = row["field_origins"] or {}

    def shown(field: str, value: Any) -> Any:
        if not withheld or field in ("parent_id", "position"):
            return value
        if field == "title":
            return value if row["origin"] == "user" else None
        return value if origins.get(field) == "user" else None

    was = {"title": base["title"], "parent_id": base["parent_id"], "position": base["position"]}
    now = {"title": row["title"], "parent_id": row["parent_id"], "position": row["position"]}
    was |= {f"fields.{k}": v for k, v in (base["fields"] or {}).items()}
    now |= {f"fields.{k}": v for k, v in (row["fields"] or {}).items()}
    out = []
    for field in sorted(set(was) | set(now)):
        if was.get(field) != now.get(field):
            name = field.removeprefix("fields.")
            out.append(
                {
                    "field": field,
                    "was": shown(name, jsonable(was.get(field))),
                    "now": shown(name, jsonable(now.get(field))),
                }
            )
    return out, by


def jsonable(value: Any) -> Any:
    return str(value) if isinstance(value, uuid.UUID) else value


# ---------------------------------------------------------------- routes


@router.get(
    BASE, response_model=Tree, summary="The project's breakdown tree, checked against its Jira target"
)
def get_tree(
    request: Request,
    response: Response,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    include_nodes: bool = True,
):
    """`include_nodes=false` leaves the items out (INPROOM-348): a large tree is read a page at a time from
    `GET …/breakdown/nodes`; suggestions, the latest run and coverage stay."""
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, "project.read", project_id)
        body = tree_body(conn, access.project, include_nodes=include_nodes)
    response.headers["ETag"] = f'"{body["version"]}"'
    return body


@router.put(
    BASE + "/target",
    response_model=Tree,
    summary="Choose the Jira project the tree would be published to; pins its current schema. Contributors",
    responses={403: PROBLEM, 404: PROBLEM, 409: PROBLEM, 412: PROBLEM, 428: PROBLEM},
)
def put_target(
    request: Request,
    response: Response,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    payload: Annotated[TargetUpdate, Body()],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
):
    expected = parse_if_match(if_match, "tree")
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, EDIT, project_id, lock="no_key")
        _writable(access.project)
        ensure_editable(conn, project_id)
        current = load_tree(conn, project_id, lock=True)
        if (current["version"] if current else 0) != expected:
            raise ApiError(
                412,
                "PRECONDITION_FAILED",
                "Precondition failed",
                f"The tree was changed meanwhile; it is at version {current['version'] if current else 0}",
            )
        target = target_of(conn, access.project, payload.jira_source_id)
        if payload.jira_source_id is not None and target is None:
            raise ApiError(404, "JIRA_SOURCE_NOT_FOUND", "Not found", "No such Jira source in this project")
        tree = ensure_tree(conn, principal, access.project)
        conn.execute(
            update(breakdown_trees)
            .where(breakdown_trees.c.id == tree["id"])
            .values(
                jira_source_id=payload.jira_source_id,
                schema_version=target["schema_version"] if target else None,
                version=breakdown_trees.c.version + 1,
                updated_by=principal.user_id,
                updated_at=func.now(),
            )
        )
        _record(
            conn,
            principal,
            request,
            "breakdown.target.updated",
            project_id,
            "breakdown_tree",
            tree["id"],
            {
                "jira_source_id": str(payload.jira_source_id) if payload.jira_source_id else None,
                "jira_key": target["jira_key"] if target else None,
                "schema_version": target["schema_version"] if target else None,
            },
        )
        body = tree_body(conn, access.project)
    response.headers["ETag"] = f'"{body["version"]}"'
    return body


@router.post(
    BASE + "/nodes",
    response_model=Node,
    status_code=201,
    summary="Add an Epic, a Story under an Epic, or a Subtask under a Story by hand. Contributors",
    responses={403: PROBLEM, 404: PROBLEM, 409: PROBLEM, 422: PROBLEM},
)
def create_node(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    payload: Annotated[NodeCreate, Body()],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    def handler(conn: Connection) -> tuple[int, dict[str, Any]]:
        access = authorize(conn, principal, request, EDIT, project_id, lock="no_key")
        _writable(access.project)
        ensure_editable(conn, project_id)
        tree = ensure_tree(conn, principal, access.project)
        parent = check_parent(conn, project_id, tree["id"], payload.kind, payload.parent_id)
        n = breakdown_nodes.c
        position = conn.execute(
            select(func.coalesce(func.max(n.position) + 1, 0)).where(
                n.tree_id == tree["id"],
                n.parent_id == payload.parent_id if payload.parent_id else n.parent_id.is_(None),
            )
        ).scalar_one()
        node_id = uuid.uuid4()
        title = payload.title.strip() or payload.title
        fields = {"description": payload.description} if payload.description else {}
        target = target_of(conn, access.project, tree["jira_source_id"])
        conn.execute(
            insert(breakdown_nodes).values(
                id=node_id,
                tenant_id=principal.tenant_id,
                project_id=project_id,
                tree_id=tree["id"],
                parent_id=payload.parent_id,
                kind=payload.kind,
                ref=write_plan.make_ref(parent["ref"] if parent else None, payload.kind, str(node_id)),
                position=position,
                origin="user",
                title=title,
                fields=fields,
                field_origins=dict.fromkeys(fields, "user"),
                original_description=payload.description,
                validation=validate(payload.kind, fields, target),
                created_by=principal.user_id,
                updated_by=principal.user_id,
            )
        )
        row = load_node(conn, project_id, node_id)
        write_revision(conn, principal, row, "user_create")
        _record(
            conn,
            principal,
            request,
            "breakdown.node.created",
            project_id,
            "breakdown_node",
            node_id,
            {"kind": payload.kind, "parent_id": str(payload.parent_id) if payload.parent_id else None},
        )
        return 201, node_body(row, target, Seen(conn, access.project))

    fingerprint = request_fingerprint(
        "POST", (BASE + "/nodes").format(project_id=project_id), payload.model_dump(mode="json")
    )
    return run_idempotent(principal.tenant_id, idempotency_key, fingerprint, handler)


def apply_edit(
    conn: Connection,
    principal: Principal,
    request: Request,
    project: dict[str, Any],
    node_id: uuid.UUID,
    expected: int,
    payload: NodeUpdate,
) -> tuple[dict[str, Any], dict[str, Any] | None, Seen]:
    """The edit, inside the caller's transaction; the caller authorized and checked the tree is editable.
    Shared by the route and the bulk route (INPROOM-346).
    Returns (the node, the target, the reader's view)."""
    row = load_node(conn, project["id"], node_id, lock=True)
    tree = load_tree(conn, project["id"])
    target = target_of(conn, project, tree["jira_source_id"] if tree else None)
    seen = Seen(conn, project)
    _stale(row, expected, target, seen)
    sent = (
        {
            k: v
            for k, v in payload.fields.model_dump(mode="json").items()
            if k in payload.fields.model_fields_set
        }
        if payload.fields
        else {}
    )
    fields = {**(row["fields"] or {}), **sent}
    fields = {k: v for k, v in fields.items() if v is not None}
    origins = {**(row["field_origins"] or {}), **dict.fromkeys(sent, "user")}
    origins = {k: v for k, v in origins.items() if k in fields}
    changed = sorted(sent) + (["title"] if payload.title is not None else [])
    if not changed:
        raise unprocessable("NOTHING_TO_CHANGE", "Send a title or at least one field")
    conn.execute(
        update(breakdown_nodes)
        .where(breakdown_nodes.c.id == node_id)
        .values(
            title=(payload.title.strip() or payload.title) if payload.title is not None else row["title"],
            fields=fields,
            field_origins=origins,
            validation=validate(row["kind"], fields, target),
            revision=row["revision"] + 1,
            version=row["version"] + 1,
            updated_by=principal.user_id,
            updated_at=func.now(),
        )
    )
    row = load_node(conn, project["id"], node_id)
    write_revision(conn, principal, row, "user_edit")
    _record(
        conn,
        principal,
        request,
        "breakdown.node.updated",
        project["id"],
        "breakdown_node",
        node_id,
        {"changed": changed, "revision": row["revision"]},
    )
    return row, target, seen


@router.patch(
    BASE + "/nodes/{node_id}",
    response_model=Node,
    summary="Edit a node's title and contract fields; each field sent becomes a human field. Contributors",
    responses={403: PROBLEM, 404: PROBLEM, 409: PROBLEM, 412: PROBLEM, 422: PROBLEM, 428: PROBLEM},
)
def update_node(
    request: Request,
    response: Response,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    node_id: uuid.UUID,
    payload: Annotated[NodeUpdate, Body()],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
):
    expected = parse_if_match(if_match, "node")
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, EDIT, project_id, lock="no_key")
        _writable(access.project)
        ensure_editable(conn, project_id)
        row, target, seen = apply_edit(conn, principal, request, access.project, node_id, expected, payload)
        body = node_body(row, target, seen)
    response.headers["ETag"] = f'"{body["version"]}"'
    return body


@router.get(
    BASE + "/nodes/{node_id}/revisions",
    response_model=list[NodeRevision],
    summary="Every revision of a node, oldest first; a removed node's too",
    responses={403: PROBLEM, 404: PROBLEM},
)
def node_revisions(request: Request, principal: CurrentPrincipal, project_id: uuid.UUID, node_id: uuid.UUID):
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, "project.read", project_id)
        node = load_node(conn, project_id, node_id, removed=True)
        seen = Seen(conn, access.project)
        r = breakdown_node_revisions.c
        rows = conn.execute(
            select(breakdown_node_revisions).where(r.node_id == node_id).order_by(r.n)
        ).mappings()
        out = []
        for row in rows:  # the stored revisions never change; what the reader sees follows the node's sources
            body = {k: row[k] for k in NodeRevision.model_fields if k in row}
            body = seen.node(
                body | {"source_refs": node["source_refs"], "origin": node["origin"]},
                row["field_origins"] or {},
            )
            body["match"] = seen.match(body.get("match"))
            out.append(NodeRevision(**{k: body[k] for k in NodeRevision.model_fields if k in body}))
        return out


@router.get(
    BASE + "/plan",
    response_model=WritePlan,
    summary="What publishing would do, node by node, and what blocks it. Read-only: never writes to Jira",
    responses={403: PROBLEM, 404: PROBLEM},
)
def get_plan(request: Request, principal: CurrentPrincipal, project_id: uuid.UUID):
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, "project.read", project_id)
        return plan_now(conn, access.project)["plan"]


def plan_now(
    conn: Connection, project: dict[str, Any], exclude: dict[str, Any] | None = None
) -> dict[str, Any]:
    """The write plan as the reader may see it now, with what it was built from: {plan, tree, target, nodes}.
    The nodes are as shown (titles withheld where a hidden source wrote them). Shared by the plan preview and
    the breakdown review (INPROOM-323), so a review always submits exactly what the preview shows.
    A node an earlier approval published carries `published` (INPROOM-334): it is reused or updated, never
    created again. `exclude` is a proposal whose own publishing does not count (its freshness check)."""
    from app.breakdown import payload as payloads
    from app.breakdown import published

    tree = load_tree(conn, project["id"])
    source_id = tree["jira_source_id"] if tree else default_source(conn, project)
    target = target_of(conn, project, source_id)
    nodes = load_nodes(conn, tree["id"] if tree else None)
    seen = Seen(conn, project)
    earlier = published.load(conn, nodes, exclude)
    by_id = {n["id"]: n for n in nodes}
    for n in nodes:
        n["validation"] = validate(n["kind"], n["fields"] or {}, target)
        shown = seen.node(n, n["field_origins"] or {})
        n["title"] = shown["title"]  # INPROOM-317: never a hidden source's words, here either
        n["fields"] = shown["fields"]
        n["hidden_blockers"] = (
            [{"code": "SOURCE_HIDDEN", "detail": "Written from a source you may no longer see"}]
            if shown["withheld"]
            else []
        )
        if n["id"] in earlier:
            # in tree order, so the parent is already reconciled
            n["published"] = payloads.reconcile(n, earlier[n["id"]], by_id.get(n["parent_id"]))
    extra: list[dict[str, str]] = []
    if project["mode"] == "MIGRATION":  # INPROOM-315: matched against the existing Jira scope
        from app.breakdown import match as mt

        extra = mt.freshness(conn, project, target) if nodes else []
        per_node = mt.node_blockers(conn, project, nodes)
        for n in nodes:
            n["match_blockers"] = per_node.get(n["id"], [])
    plan = write_plan.build(nodes, target, tree["schema_version"] if tree else None, extra)
    return {"plan": plan, "tree": tree, "target": target, "nodes": nodes}
