"""Moving, reordering and copying breakdown items (INPROOM-345 / story INPROOM-97, agreed 2026-12-21).

An item keeps its kind: a Story moves under another Epic, a Subtask under another Story, and an Epic only
reorders at the top. Everything below an item moves with it. A moved item keeps its `ref`, its identity in
Jira, so a published item's move is a parent change in the next review; Jira gets it only through an
approved publish. A reorder changes only the order in INPROOM: Jira has no order to write.

A copy is a new hand-made draft (with or without what is below it), with new refs and no link to the
original's Jira issue. It keeps the titles, fields, field origins, original description and citations, so it
is refused when any copied item was written from a source the person may no longer see.

Nothing here writes to Jira. Refusals are audited (outcome FAILED) in their own transaction.

Permissions: `project.requirements.edit` (contributors).
"""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Body, Header, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import Connection, func, insert, select, update

from app import audit
from app.api_errors import ApiError, conflict, unprocessable
from app.auth import CurrentPrincipal, Principal
from app.authz import authorize
from app.breakdown import plan as write_plan
from app.breakdown.seen import Seen
from app.breakdown.validate import validate
from app.db import tenant_session
from app.db_schema import breakdown_nodes, breakdown_runs
from app.idempotency import request_fingerprint, run_idempotent
from app.modules.breakdown import (
    BASE,
    EDIT,
    PROBLEM,
    Node,
    _record,
    _stale,
    _writable,
    check_parent,
    ensure_editable,
    load_node,
    load_nodes,
    load_tree,
    node_body,
    target_of,
    write_revision,
)
from app.modules.breakdown_remove import _subtree
from app.modules.settings import parse_if_match

router = APIRouter(tags=["breakdown"])
AUDITED = (409, 412, 422)  # business refusals; 403 is audited as DENIED by authorize


class Move(BaseModel):
    model_config = ConfigDict(extra="forbid")
    parent_id: uuid.UUID | None = None  # an Epic's is always null
    before: uuid.UUID | None = None  # the sibling to go in front of; null: last


class Copy(Move):
    children: bool = False  # copy everything below the item too


class Copied(BaseModel):
    nodes: list[Node]  # the copies in tree order; the first is the copy of the item


def no_run(conn: Connection, tree_id: uuid.UUID) -> None:
    r = breakdown_runs.c
    if conn.execute(select(r.id).where(r.tree_id == tree_id, r.status.in_(("queued", "running")))).first():
        raise conflict("RUN_IN_PROGRESS", "Suggestions are being generated; wait for the run to finish")


def new_parent(
    conn: Connection, project_id: uuid.UUID, tree_id: uuid.UUID, kind: str, parent_id: uuid.UUID | None
) -> dict[str, Any] | None:
    """The parent rules of `check_parent`; a removed parent is refused in words, an unknown one is 404."""
    if parent_id is not None:
        parent = load_node(conn, project_id, parent_id, removed=True)
        if parent["removed_at"] is not None:
            raise unprocessable("INVALID_PARENT", "That parent was removed; restore it first")
    return check_parent(conn, project_id, tree_id, kind, parent_id)


def siblings(conn: Connection, tree_id: uuid.UUID, parent_id: uuid.UUID | None) -> list[dict[str, Any]]:
    """The items under a parent in tree order (as `ordered` sorts them)."""
    n = breakdown_nodes.c
    rows = conn.execute(
        select(n.id, n.position, n.created_at).where(
            n.tree_id == tree_id,
            n.removed_at.is_(None),
            n.parent_id == parent_id if parent_id else n.parent_id.is_(None),
        )
    ).mappings()
    return sorted((dict(r) for r in rows), key=lambda r: (r["position"], r["created_at"], str(r["id"])))


def renumber(conn: Connection, rows: list[dict[str, Any]], order: list[uuid.UUID]) -> None:
    """Dense positions 0..n-1 in `order`. A sibling shifted by someone else's move gets no revision: the order
    belongs to the parent's list, and the moved item's revision records its new place."""
    was = {r["id"]: r["position"] for r in rows}
    for position, node_id in enumerate(order):
        if node_id in was and was[node_id] != position:
            n = breakdown_nodes.c
            conn.execute(update(breakdown_nodes).where(n.id == node_id).values(position=position))


def place(
    conn: Connection, tree_id: uuid.UUID, parent_id: uuid.UUID | None, node_id: uuid.UUID, before
) -> tuple[int, list[uuid.UUID]]:
    """Make room for `node_id` under `parent_id` in front of `before` (last when None): (its position, the
    order before the change)."""
    rows = siblings(conn, tree_id, parent_id)
    was = [r["id"] for r in rows]
    others = [i for i in was if i != node_id]
    if before is None:
        at = len(others)
    elif before in others:
        at = others.index(before)
    else:
        raise unprocessable("INVALID_POSITION", "`before` must be another item under the new parent")
    renumber(conn, rows, [*others[:at], node_id, *others[at:]])
    return at, was


def refused_audited(principal: Principal, request: Request, action: str, project_id, node_id, exc: ApiError):
    """A business refusal (409, 412, 422) as a FAILED audit event; no `node_id`: the tree (a bulk request)."""
    if exc.status in AUDITED:
        audit.record_standalone(
            principal,
            action,
            "breakdown_node" if node_id else "breakdown_tree",
            str(node_id) if node_id else None,
            outcome="FAILED",
            trace_id=getattr(request.state, "trace_id", None),
            reason=f"{exc.code}: {exc.detail or exc.title}"[:500],
            project_id=project_id,
        )


def apply_move(
    conn: Connection,
    principal: Principal,
    request: Request,
    project: dict[str, Any],
    node_id: uuid.UUID,
    expected: int,
    payload: Move,
) -> tuple[dict[str, Any], dict[str, Any] | None, Seen]:
    """The move, inside the caller's transaction; the caller authorized and checked the tree is editable.
    Shared by the route and the bulk route (INPROOM-346).
    Returns (the node, the target, the reader's view)."""
    tree = load_tree(conn, project["id"], lock=True)  # one position change at a time
    row = load_node(conn, project["id"], node_id, lock=True)
    assert tree is not None  # a node has a tree
    target = target_of(conn, project, tree["jira_source_id"])
    seen = Seen(conn, project)
    _stale(row, expected, target, seen)
    no_run(conn, tree["id"])
    new_parent(conn, project["id"], tree["id"], row["kind"], payload.parent_id)
    if payload.before == node_id:
        raise unprocessable("INVALID_POSITION", "An item cannot go in front of itself")
    position, was = place(conn, tree["id"], payload.parent_id, node_id, payload.before)
    same_parent = payload.parent_id == row["parent_id"]
    if same_parent and was.index(node_id) == position:
        raise unprocessable("NOTHING_TO_CHANGE", "The item is already there")
    if not same_parent:  # close the gap it leaves
        rows = siblings(conn, tree["id"], row["parent_id"])
        renumber(conn, rows, [r["id"] for r in rows if r["id"] != node_id])
    conn.execute(
        update(breakdown_nodes)
        .where(breakdown_nodes.c.id == node_id)
        .values(
            parent_id=payload.parent_id,
            position=position,
            revision=row["revision"] + 1,
            version=row["version"] + 1,
            updated_by=principal.user_id,
            updated_at=func.now(),
        )
    )
    moved = load_node(conn, project["id"], node_id)
    write_revision(conn, principal, moved, "user_move")
    _record(
        conn,
        principal,
        request,
        "breakdown.node.moved",
        project["id"],
        "breakdown_node",
        node_id,
        {
            "from_parent": str(row["parent_id"]) if row["parent_id"] else None,
            "to_parent": str(payload.parent_id) if payload.parent_id else None,
            "position": position,
            "published_key": row["published_key"],
        },
    )
    return moved, target, seen


@router.post(
    BASE + "/nodes/{node_id}/move",
    response_model=Node,
    summary="Move an item, with everything below it, to another valid parent or place among its siblings. "
    "A published item's new parent reaches Jira only through an approved publish. Contributors",
    responses={s: PROBLEM for s in (400, 403, 404, 409, 412, 422, 428)},
)
def move_node(
    request: Request,
    response: Response,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    node_id: uuid.UUID,
    payload: Annotated[Move, Body()],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
):
    expected = parse_if_match(if_match, "node")
    try:
        with tenant_session(principal.tenant_id) as conn:
            access = authorize(conn, principal, request, EDIT, project_id, lock="no_key")
            project = access.project
            _writable(project)
            ensure_editable(conn, project_id)
            moved, target, seen = apply_move(conn, principal, request, project, node_id, expected, payload)
            body = node_body(moved, target, seen)
    except ApiError as exc:
        refused_audited(principal, request, "breakdown.node.move_refused", project_id, node_id, exc)
        raise
    response.headers["ETag"] = f'"{body["version"]}"'
    return body


@router.post(
    BASE + "/nodes/{node_id}/copy",
    response_model=Copied,
    status_code=201,
    summary="Copy an item, with or without everything below it, as new hand-made drafts under a valid "
    "parent. Never linked to the original's Jira issue. Contributors",
    responses={s: PROBLEM for s in (400, 403, 404, 409, 422)},
)
def copy_node(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    node_id: uuid.UUID,
    payload: Annotated[Copy, Body()],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    def handler(conn: Connection) -> tuple[int, dict[str, Any]]:
        access = authorize(conn, principal, request, EDIT, project_id, lock="no_key")
        project = access.project
        _writable(project)
        ensure_editable(conn, project_id)
        tree = load_tree(conn, project_id, lock=True)
        source = load_node(conn, project_id, node_id)
        assert tree is not None
        no_run(conn, tree["id"])
        parent = new_parent(conn, project_id, tree["id"], source["kind"], payload.parent_id)
        nodes = _subtree(load_nodes(conn, tree["id"]), node_id) if payload.children else [source]
        seen = Seen(conn, project)
        if any(seen.why_not(n["source_refs"]) for n in nodes):
            raise conflict(
                "SOURCE_HIDDEN",
                "One of these items was written from a source you may no longer see. Nothing was copied",
            )
        target = target_of(conn, project, tree["jira_source_id"])
        copies: dict[uuid.UUID, dict[str, Any]] = {}
        for n in nodes:  # parents first
            new_id = uuid.uuid4()
            if n["id"] == node_id:
                parent_id, parent_ref = payload.parent_id, parent["ref"] if parent else None
                position, _ = place(conn, tree["id"], parent_id, new_id, payload.before)
            else:
                up = copies[n["parent_id"]]
                parent_id, parent_ref, position = up["id"], up["ref"], n["position"]
            conn.execute(
                insert(breakdown_nodes).values(
                    id=new_id,
                    tenant_id=principal.tenant_id,
                    project_id=project_id,
                    tree_id=tree["id"],
                    parent_id=parent_id,
                    kind=n["kind"],
                    ref=write_plan.make_ref(parent_ref, n["kind"], str(new_id)),
                    position=position,
                    origin="user",
                    title=n["title"],
                    fields=n["fields"],
                    field_origins=n["field_origins"],
                    original_description=n["original_description"],
                    source_refs=n["source_refs"],
                    model=n["model"],
                    validation=validate(n["kind"], n["fields"] or {}, target),
                    created_by=principal.user_id,
                    updated_by=principal.user_id,
                )
            )
            copies[n["id"]] = load_node(conn, project_id, new_id)
            write_revision(conn, principal, copies[n["id"]], "user_copy")
        _record(
            conn,
            principal,
            request,
            "breakdown.node.copied",
            project_id,
            "breakdown_node",
            copies[node_id]["id"],
            {
                "from": str(node_id),
                "parent_id": str(payload.parent_id) if payload.parent_id else None,
                "items": len(copies),
            },
        )
        body = Copied(nodes=[node_body(c, target, seen) for c in copies.values()])
        return 201, body.model_dump(mode="json")

    path = (BASE + "/nodes/{node_id}/copy").format(project_id=project_id, node_id=node_id)
    fingerprint = request_fingerprint("POST", path, payload.model_dump(mode="json"))
    try:
        return run_idempotent(principal.tenant_id, idempotency_key, fingerprint, handler)
    except ApiError as exc:
        refused_audited(principal, request, "breakdown.node.copy_refused", project_id, node_id, exc)
        raise
