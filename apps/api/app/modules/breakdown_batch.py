"""Restoring removed breakdown items, and the all-or-nothing bulk route (INPROOM-346 / story INPROOM-97,
agreed 2026-12-21).

Removal (INPROOM-344) is the archive: a restore brings an item back with everything removed together with it
(`removal_id`), last among its siblings, if its parent is in the tree. A restored item that was published was
unlinked by its removal, so the next approved review creates a new issue for it. An item removed before
migration 0055 has no removal id: it comes back with what the same person's removal took below it then.

The bulk route runs up to 200 moves, edits, removals and restores in one transaction, with the single-item
code. Each operation names the item's version when it runs. The first refusal undoes everything, and its error
names the operation (`operation`, counted from 0).

Nothing here writes to Jira. Refusals are audited (outcome FAILED) in their own transaction.

Permissions: `project.requirements.edit` (contributors).
"""

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Header, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Connection, func, select, update

from app.api_errors import ApiError, conflict
from app.auth import CurrentPrincipal, Principal
from app.authz import authorize
from app.breakdown.seen import Seen
from app.connectors.registry import Transports
from app.db_schema import breakdown_nodes
from app.idempotency import request_fingerprint, run_idempotent
from app.modules.breakdown import (
    BASE,
    EDIT,
    PROBLEM,
    NodeUpdate,
    _record,
    _stale,
    _writable,
    apply_edit,
    ensure_editable,
    load_node,
    load_tree,
    target_of,
    write_revision,
)
from app.modules.breakdown_move import Move, apply_move, no_run, place, refused_audited
from app.modules.breakdown_remove import Remove, apply_remove
from app.modules.settings import parse_if_match

router = APIRouter(tags=["breakdown"])
MAX_OPERATIONS = 200


class Restored(BaseModel):
    restored: list[uuid.UUID]  # the item and what was removed with it, parents first


class _Op(BaseModel):
    model_config = ConfigDict(extra="forbid")
    node_id: uuid.UUID
    version: int = Field(ge=1)  # the item's version when this operation runs


class MoveOp(_Op, Move):
    op: Literal["move"]


class EditOp(_Op, NodeUpdate):
    op: Literal["edit"]


class RemoveOp(_Op, Remove):
    op: Literal["remove"]


class RestoreOp(_Op):
    op: Literal["restore"]


Operation = Annotated[MoveOp | EditOp | RemoveOp | RestoreOp, Field(discriminator="op")]


class Batch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operations: Annotated[list[Operation], Field(min_length=1, max_length=MAX_OPERATIONS)]


class Done(BaseModel):
    op: str
    node_id: uuid.UUID
    nodes: list[uuid.UUID]  # every item it changed
    version: int | None  # the item's version afterwards; null when it was removed


class BatchResult(BaseModel):
    results: list[Done]


def _group(conn: Connection, tree_id: uuid.UUID, node: dict[str, Any]) -> list[dict[str, Any]]:
    """What the node's removal took out, parents first."""
    n = breakdown_nodes.c
    if node["removal_id"] is not None:
        rows = conn.execute(
            select(breakdown_nodes)
            .where(n.tree_id == tree_id, n.removal_id == node["removal_id"], n.removed_at.is_not(None))
            .with_for_update()
        ).mappings()
        group = [dict(r) for r in rows]
    else:  # before migration 0055: what the same removal took below it, which came after it
        rows = conn.execute(
            select(breakdown_nodes)
            .where(
                n.tree_id == tree_id,
                n.removal_id.is_(None),
                n.removed_by == node["removed_by"],
                n.removed_at >= node["removed_at"],
            )
            .with_for_update()
        ).mappings()
        removed = {r["id"]: dict(r) for r in rows}
        group, ids = [removed[node["id"]]], {node["id"]}
        while more := [r for r in removed.values() if r["parent_id"] in ids and r["id"] not in ids]:
            group += more
            ids |= {r["id"] for r in more}
    ids = {g["id"] for g in group}
    depth: dict[uuid.UUID, int] = {}

    def level(g: dict[str, Any]) -> int:
        if g["id"] not in depth:
            up = (
                next((p for p in group if p["id"] == g["parent_id"]), None) if g["parent_id"] in ids else None
            )
            depth[g["id"]] = 0 if up is None else level(up) + 1
        return depth[g["id"]]

    return sorted(group, key=lambda g: (level(g), g["position"], str(g["id"])))


def apply_restore(
    conn: Connection,
    principal: Principal,
    request: Request,
    project: dict[str, Any],
    node_id: uuid.UUID,
    expected: int,
) -> list[uuid.UUID]:
    """The restore, in the caller's transaction; the caller checked access and that the tree is editable."""
    tree = load_tree(conn, project["id"], lock=True)
    node = load_node(conn, project["id"], node_id, lock=True, removed=True)
    assert tree is not None
    seen = Seen(conn, project)
    _stale(node, expected, target_of(conn, project, tree["jira_source_id"]), seen)
    if node["removed_at"] is None:
        raise conflict("NOT_REMOVED", "This item is in the tree: there is nothing to restore")
    no_run(conn, tree["id"])
    group = _group(conn, tree["id"], node)
    ids = {g["id"] for g in group}
    for g in group:
        if g["parent_id"] is not None and g["parent_id"] not in ids:
            parent = load_node(conn, project["id"], g["parent_id"], removed=True)
            if parent["removed_at"] is not None:
                raise ApiError(
                    409,
                    "PARENT_REMOVED",
                    "Conflict",
                    "The item it sits under was removed too: restore that first. Nothing was restored",
                    parent_id=str(parent["id"]),
                )
    if any(seen.why_not(g["source_refs"]) for g in group):
        raise conflict(
            "SOURCE_HIDDEN",
            "One of these items was written from a source you may no longer see. Nothing was restored",
        )
    for g in group:  # parents first
        top = g["parent_id"] not in ids
        position = place(conn, tree["id"], g["parent_id"], g["id"], None)[0] if top else g["position"]
        conn.execute(
            update(breakdown_nodes)
            .where(breakdown_nodes.c.id == g["id"])
            .values(
                removed_at=None,
                removed_by=None,
                removed_reason=None,
                removal_id=None,
                position=position,
                revision=g["revision"] + 1,
                version=g["version"] + 1,
                updated_by=principal.user_id,
                updated_at=func.now(),
            )
        )
        write_revision(conn, principal, load_node(conn, project["id"], g["id"]), "restored")
        _record(
            conn,
            principal,
            request,
            "breakdown.node.restored",
            project["id"],
            "breakdown_node",
            g["id"],
            {
                "kind": g["kind"],
                "ref": g["ref"],
                "with": str(node_id),
                "removed_at": g["removed_at"].isoformat(),
            },
        )
    return [g["id"] for g in group]


@router.post(
    BASE + "/nodes/{node_id}/restore",
    response_model=Restored,
    summary="Restore a removed item with everything removed together with it, last among its siblings. "
    "Published ones come back unlinked: the next approved review creates new issues. Contributors",
    responses={s: PROBLEM for s in (400, 403, 404, 409, 412, 422, 428)},
)
def restore_node(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    node_id: uuid.UUID,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    expected = parse_if_match(if_match, "node")

    def handler(conn: Connection) -> tuple[int, dict[str, Any]]:
        access = authorize(conn, principal, request, EDIT, project_id, lock="no_key")
        _writable(access.project)
        ensure_editable(conn, project_id)
        restored = apply_restore(conn, principal, request, access.project, node_id, expected)
        return 200, Restored(restored=restored).model_dump(mode="json")

    path = (BASE + "/nodes/{node_id}/restore").format(project_id=project_id, node_id=node_id)
    fingerprint = request_fingerprint("POST", path, {"v": expected})
    try:
        return run_idempotent(principal.tenant_id, idempotency_key, fingerprint, handler)
    except ApiError as exc:
        refused_audited(principal, request, "breakdown.node.restore_refused", project_id, node_id, exc)
        raise


@router.post(
    BASE + "/batch",
    response_model=BatchResult,
    summary=f"Up to {MAX_OPERATIONS} moves, edits, removals and restores in one transaction: all of them or "
    "none. Each names the item's version when it runs; a refusal names its operation. Contributors",
    responses={s: PROBLEM for s in (400, 403, 404, 409, 412, 422, 503)},
)
def batch(
    request: Request,
    principal: CurrentPrincipal,
    transports: Transports,
    project_id: uuid.UUID,
    payload: Annotated[Batch, Body()],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    def handler(conn: Connection) -> tuple[int, dict[str, Any]]:
        access = authorize(conn, principal, request, EDIT, project_id, lock="no_key")
        project = access.project
        _writable(project)
        ensure_editable(conn, project_id)
        results = []
        for i, op in enumerate(payload.operations):
            try:
                if isinstance(op, MoveOp):
                    row = apply_move(conn, principal, request, project, op.node_id, op.version, op)[0]
                    done = ([row["id"]], row["version"])
                elif isinstance(op, EditOp):
                    row = apply_edit(conn, principal, request, project, op.node_id, op.version, op)[0]
                    done = ([row["id"]], row["version"])
                elif isinstance(op, RemoveOp):
                    out = apply_remove(
                        conn, principal, request, transports, project, op.node_id, op.version, op
                    )
                    done = (out["removed"], None)
                else:
                    restored = apply_restore(conn, principal, request, project, op.node_id, op.version)
                    done = (restored, load_node(conn, project_id, op.node_id)["version"])
            except ApiError as exc:
                exc.extra["operation"] = i
                exc.detail = f"Operation {i} ({op.op}): {exc.detail or exc.title}"
                raise
            results.append(Done(op=op.op, node_id=op.node_id, nodes=done[0], version=done[1]))
        _record(
            conn,
            principal,
            request,
            "breakdown.batch.applied",
            project_id,
            "breakdown_tree",
            load_tree(conn, project_id)["id"],  # type: ignore[index]
            {"operations": [r.op for r in results], "items": sum(len(r.nodes) for r in results)},
        )
        return 200, BatchResult(results=results).model_dump(mode="json")

    path = (BASE + "/batch").format(project_id=project_id)
    fingerprint = request_fingerprint("POST", path, payload.model_dump(mode="json"))
    try:
        return run_idempotent(principal.tenant_id, idempotency_key, fingerprint, handler)
    except ApiError as exc:
        refused_audited(principal, request, "breakdown.batch_refused", project_id, None, exc)
        raise
