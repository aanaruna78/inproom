"""Removing a breakdown item with everything below it (INPROOM-344 / story INPROOM-50, agreed 2026-12-20).

An item goes only when no Jira issue is left behind without it: it was never published, it was unlinked, or
Jira confirms, now, that its issue is missing or moved. The person names everything below the item, so what
goes is exactly the list they saw; if one of them cannot go, nothing does.

Nothing here writes to Jira. A removed node keeps its row, revisions, decisions and publish history, and its
`ref` is never reused. Any approval from before a removal is stale.
"""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Body, Header, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Connection, func, insert, select, update

from app.api_errors import ApiError, conflict
from app.auth import CurrentPrincipal, Principal
from app.authz import authorize
from app.breakdown import published
from app.breakdown.seen import Seen
from app.connectors.registry import Transports
from app.db_schema import (
    breakdown_link_decisions,
    breakdown_links,
    breakdown_nodes,
    breakdown_publish_items,
    breakdown_runs,
    breakdown_suggestions,
)
from app.idempotency import request_fingerprint, run_idempotent
from app.modules.breakdown import (
    BASE,
    EDIT,
    PROBLEM,
    _record,
    _stale,
    _writable,
    ensure_editable,
    load_node,
    load_nodes,
    load_tree,
    target_of,
    write_revision,
)
from app.modules.breakdown_links import hidden, jira_reader
from app.modules.settings import parse_if_match

router = APIRouter(tags=["breakdown"])


class Remove(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # every item below it, as the person saw them; empty when there is none
    below: Annotated[list[uuid.UUID], Field(max_length=5000)]
    reason: Annotated[str, Field(max_length=2000)] | None = None


class Removed(BaseModel):
    removed: list[uuid.UUID]  # the item, then everything below it in tree order
    suggestions_closed: int  # pending suggestions for them, which can no longer be accepted


def _subtree(nodes: list[dict[str, Any]], root: uuid.UUID) -> list[dict[str, Any]]:
    """The node and everything below it; `nodes` are in tree order, so a parent comes before its children."""
    ids = {root}
    for n in nodes:
        if n["parent_id"] in ids:
            ids.add(n["id"])
    return [n for n in nodes if n["id"] in ids]


def _unsettled(conn: Connection, nodes: list[dict[str, Any]]) -> dict[str, Any] | None:
    """A node that may be in Jira without INPROOM knowing its key: its last write had no known result."""
    i = breakdown_publish_items.c
    newest = (
        select(i.node_id, i.state, i.code)
        .where(i.node_id.in_([n["id"] for n in nodes if not n["published_key"]]))
        .distinct(i.node_id)
        .order_by(i.node_id, i.updated_at.desc(), i.id)
    )
    for row in conn.execute(newest):
        if row.state == "held" or (row.state == "waiting" and row.code == "TOOL_WRITE_IN_PROGRESS"):
            return next(n for n in nodes if n["id"] == row.node_id)
    return None


def _confirm_gone(
    conn: Connection,
    request: Request,
    principal: Principal,
    transports: dict[str, Any],
    project: dict[str, Any],
    nodes: list[dict[str, Any]],
    seen: Seen,
) -> dict[uuid.UUID, dict[str, Any]]:
    """{published node: its link as Jira answers now}. Refuses at the first issue that still exists."""
    issued = [n for n in nodes if n["published_key"]]
    if not issued:
        return {}
    known = published.issued(conn, issued)
    li = breakdown_links.c
    rows = conn.execute(
        select(breakdown_links).where(li.node_id.in_([n["id"] for n in issued])).with_for_update()
    )
    links = {x["node_id"]: dict(x) for x in rows.mappings()}
    by_source: dict[str, list[dict[str, Any]]] = {}
    for n in issued:
        source_id = known[n["id"]]["source_id"]
        # published moments ago: not checked, so no link yet
        link = links.get(n["id"]) or {"jira_key": n["published_key"], "baseline": {}}
        links[n["id"]] = link | {"source_id": uuid.UUID(str(source_id))}
        if why := hidden(conn, project, n, links[n["id"]], seen):
            raise conflict("LINK_WITHHELD", f"You may not see the issue of {n['ref']} now: {why}")
        by_source.setdefault(str(source_id), []).append(n)
    out = {}
    for source_id, mine in by_source.items():
        with jira_reader(request, principal, transports, project["id"], uuid.UUID(source_id)) as read:
            for n in mine:
                now = read(links[n["id"]], known[n["id"]])
                if now["state"] not in ("missing", "moved"):
                    raise ApiError(
                        409,
                        "ISSUE_STILL_LINKED",
                        "Conflict",
                        f"{n['published_key']} is still in Jira: removing its item would leave it behind. "
                        "Nothing was removed",
                        node_id=str(n["id"]),
                        jira_key=n["published_key"],
                    )
                out[n["id"]] = now
    return out


def _close_suggestions(conn: Connection, tree_id: uuid.UUID, gone: set[uuid.UUID]) -> int:
    """Pending suggestions for the removed nodes, or under what was proposed for them."""
    s = breakdown_suggestions.c
    rows = conn.execute(
        select(s.id, s.node_id, s.parent_suggestion_id, s.state, s.payload["node_id"].astext.label("became"))
        .where(s.tree_id == tree_id, s.state.in_(("pending", "accepted")))
        .order_by(s.id)
    ).all()
    nodes = {str(i) for i in gone}
    under = {r.id for r in rows if r.state == "accepted" and r.became in nodes}
    closing: set[uuid.UUID] = set()
    while more := {
        r.id
        for r in rows
        if r.state == "pending"
        and r.id not in closing
        and (r.node_id in gone or r.parent_suggestion_id in under | closing)
    }:
        closing |= more
    if closing:
        conn.execute(
            update(breakdown_suggestions)
            .where(s.id.in_(closing))
            .values(state="superseded", version=s.version + 1)
        )
    return len(closing)


def apply_remove(
    conn: Connection,
    principal: Principal,
    request: Request,
    transports: dict[str, Any],
    project: dict[str, Any],
    node_id: uuid.UUID,
    expected: int,
    payload: Remove,
) -> dict[str, Any]:
    """The removal, inside the caller's transaction; the caller authorized and checked the tree is editable.
    Shared by the route and the bulk route (INPROOM-346)."""
    node = load_node(conn, project["id"], node_id, lock=True)
    tree = load_tree(conn, project["id"])
    assert tree is not None
    seen = Seen(conn, project)
    _stale(node, expected, target_of(conn, project, tree["jira_source_id"]), seen)
    r = breakdown_runs.c
    if conn.execute(select(r.id).where(r.tree_id == tree["id"], r.status.in_(("queued", "running")))).first():
        raise conflict("RUN_IN_PROGRESS", "Suggestions are being generated; wait for the run to finish")
    nodes = _subtree(load_nodes(conn, tree["id"]), node_id)
    below = [n["id"] for n in nodes if n["id"] != node_id]
    if set(below) != set(payload.below):
        raise ApiError(
            409,
            "SUBTREE_CHANGED",
            "Conflict",
            "What is below this item is not what you confirmed. Nothing was removed",
            below=[str(i) for i in below],
        )
    if any(seen.why_not(n["source_refs"]) for n in nodes):
        raise conflict(
            "SOURCE_HIDDEN",
            "One of these items was written from a source you may no longer see. Nothing was removed",
        )
    if unknown := _unsettled(conn, nodes):
        raise conflict(
            "PUBLISH_UNSETTLED",
            f"{unknown['ref']} may be in Jira: its last write has no known result. Publish again or "
            "settle it first",
        )
    now = _confirm_gone(conn, request, principal, transports, project, nodes, seen)
    removal = uuid.uuid4()  # INPROOM-345: a restore brings back what this removal takes out, together
    for n in nodes:
        if n["id"] in now:
            conn.execute(
                insert(breakdown_link_decisions).values(
                    tenant_id=principal.tenant_id,
                    project_id=project["id"],
                    node_id=n["id"],
                    jira_key=n["published_key"],
                    choice="unlink",
                    reason=payload.reason,
                    created_by=principal.user_id,
                )
            )
            conn.execute(
                update(breakdown_links)
                .where(breakdown_links.c.node_id == n["id"])
                .values(
                    **now[n["id"]] | {"state": "unlinked"},
                    checked_at=func.now(),
                    updated_at=func.clock_timestamp(),
                )
            )
        conn.execute(
            update(breakdown_nodes)
            .where(breakdown_nodes.c.id == n["id"])
            .values(
                removed_at=func.clock_timestamp(),
                removed_by=principal.user_id,
                removed_reason=payload.reason,
                removal_id=removal,
                published_key=None,
                published_at=None,
                published_run_id=None,
                revision=n["revision"] + 1,
                version=n["version"] + 1,
                updated_by=principal.user_id,
                updated_at=func.now(),
            )
        )
        write_revision(conn, principal, n | {"revision": n["revision"] + 1}, "removed")
        _record(
            conn,
            principal,
            request,
            "breakdown.node.removed",
            project["id"],
            "breakdown_node",
            n["id"],
            {
                "kind": n["kind"],
                "ref": n["ref"],
                "with": str(node_id),  # the item the person removed
                "jira_key": n["published_key"],
                "jira": now[n["id"]]["state"] if n["id"] in now else None,
            },
        )
    closed = _close_suggestions(conn, tree["id"], {n["id"] for n in nodes})
    return Removed(removed=[n["id"] for n in nodes], suggestions_closed=closed).model_dump(mode="json")


@router.post(
    BASE + "/nodes/{node_id}/remove",
    response_model=Removed,
    summary="Remove an item and everything below it, named in `below`. Refused while any of their Jira "
    "issues still exists: Jira is asked now. History is kept. Never writes to Jira. Contributors",
    responses={s: PROBLEM for s in (400, 403, 404, 409, 412, 422, 428, 503)},
)
def remove_node(
    request: Request,
    principal: CurrentPrincipal,
    transports: Transports,
    project_id: uuid.UUID,
    node_id: uuid.UUID,
    payload: Annotated[Remove, Body()],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    expected = parse_if_match(if_match, "node")

    def handler(conn: Connection) -> tuple[int, dict[str, Any]]:
        access = authorize(conn, principal, request, EDIT, project_id, lock="no_key")
        project = access.project
        _writable(project)
        ensure_editable(conn, project_id)
        return 200, apply_remove(conn, principal, request, transports, project, node_id, expected, payload)

    path = (BASE + "/nodes/{node_id}/remove").format(project_id=project_id, node_id=node_id)
    fingerprint = request_fingerprint("POST", path, payload.model_dump(mode="json") | {"v": expected})
    return run_idempotent(principal.tenant_id, idempotency_key, fingerprint, handler)
