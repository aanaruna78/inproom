"""Paged reads of a large breakdown tree (INPROOM-347 / story INPROOM-97, agreed 2026-12-21).

`GET …/breakdown/nodes` returns one page of one of three lists, with a fixed number of queries per page:
- **one level:** the items under `parent` (the Epics when it is left out), in tree order (position, creation,
  id), each with its number of children, so a page opens what a person expands and nothing more;
- **a search** (`q`): items whose title, ref or Jira key contains the text, anywhere in the tree, each with
  its path of ancestors. An item written from a source the reader may no longer see is matched only on what
  is shown to them: never on its withheld title;
- **removed items** (`removed=true`): newest removal first, for the page's Restore list.

`kind=story` or `kind=subtask` without `parent` lists every item of that kind (the page's "Move to" choices).
`GET …/breakdown/nodes/{node}` reads one item with its path (INPROOM-348).

The whole-tree read (`GET …/breakdown`) stays for review and publishing.

Permissions: `project.read`.
"""

import base64
import json
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel
from sqlalchemy import Connection, func, or_, select, tuple_

from app.api_errors import ApiError
from app.auth import CurrentPrincipal
from app.authz import authorize
from app.breakdown.seen import Seen
from app.db import tenant_session
from app.db_schema import breakdown_links, breakdown_nodes
from app.modules.breakdown import BASE, PROBLEM, Node, load_node, load_tree, node_body, target_of

router = APIRouter(tags=["breakdown"])


class Step(BaseModel):
    id: uuid.UUID
    kind: str
    title: str  # as the reader may see it


class Row(Node):
    child_count: int = 0
    path: list[Step] = []  # search and removed lists: the ancestors, top first
    removed_at: datetime | None = None
    removed_by: str | None = None
    removed_reason: str | None = None
    removal_id: uuid.UUID | None = None  # items removed together share it, and are restored together


class Page(BaseModel):
    items: list[Row]
    next_cursor: str | None  # pass it back as `cursor` for the next page; null on the last


def _encode(mode: str, key: tuple[Any, ...]) -> str:
    raw = json.dumps([mode, *[str(k) for k in key]]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode(cursor: str, mode: str) -> list[str]:
    try:
        raw = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if not isinstance(raw, list) or raw[0] != mode or len(raw) != 4:
            raise ValueError(cursor)
        return raw[1:]
    except (ValueError, TypeError, IndexError) as exc:
        raise ApiError(400, "INVALID_CURSOR", "Bad request", "That cursor is not from this list") from exc


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _matches(row: dict[str, Any], shown: dict[str, Any], q: str) -> bool:
    """What the reader sees contains the text: the title only when it is shown to them."""
    text = q.casefold()
    keys = (row["ref"], row["jira_key"], row["published_key"])
    if any(k and text in k.casefold() for k in keys):
        return True
    if text not in row["title"].casefold():
        return False
    return not shown["withheld"] or row["origin"] == "user"  # a person's own title stays shown


def _paths(conn: Connection, rows: list[dict[str, Any]], seen: Seen) -> dict[uuid.UUID, list[dict[str, Any]]]:
    """Each row's ancestors, top first (two levels at most: Story, Epic). Two queries."""
    n = breakdown_nodes.c
    known: dict[uuid.UUID, dict[str, Any]] = {}
    wanted = {r["parent_id"] for r in rows if r["parent_id"]}
    for _ in range(2):
        if not wanted:
            break
        found = conn.execute(
            select(n.id, n.parent_id, n.kind, n.title, n.origin, n.source_refs).where(n.id.in_(list(wanted)))
        ).mappings()
        for f in found:
            known[f["id"]] = dict(f)
        wanted = {f["parent_id"] for f in known.values() if f["parent_id"] and f["parent_id"] not in known}
    out = {}
    for r in rows:
        steps, up = [], known.get(r["parent_id"])
        while up is not None:
            shown = seen.node(
                {"title": up["title"], "origin": up["origin"], "source_refs": up["source_refs"]}, {}
            )
            steps.insert(0, {"id": up["id"], "kind": up["kind"], "title": shown["title"]})
            up = known.get(up["parent_id"])
        out[r["id"]] = steps
    return out


def bodies(
    conn: Connection,
    project: dict[str, Any],
    tree: dict[str, Any],
    rows: list[dict[str, Any]],
    seen: Seen,
    *,
    paths: bool,
) -> list[dict[str, Any]]:
    """Rows as the reader may see them, with child counts, link states and (for lists that span levels) the
    path of each. A fixed number of queries."""
    n = breakdown_nodes.c
    ids = [r["id"] for r in rows]
    children = dict(
        conn.execute(
            select(n.parent_id, func.count())
            .where(n.parent_id.in_(ids), n.removed_at.is_(None))
            .group_by(n.parent_id)
        ).all()
    )
    li = breakdown_links.c
    states = dict(conn.execute(select(li.node_id, li.state).where(li.node_id.in_(ids))).all())
    steps = _paths(conn, rows, seen) if paths else {}
    target = target_of(conn, project, tree["jira_source_id"])
    items = []
    for r in rows:
        body = node_body(r | {"link_state": states.get(r["id"])}, target, seen)
        items.append(
            body
            | {
                "child_count": children.get(r["id"], 0),
                "path": steps.get(r["id"], []),
                "removed_at": r["removed_at"],
                "removed_by": r["removed_by"],
                "removed_reason": r["removed_reason"],
                "removal_id": r["removal_id"],
            }
        )
    return items


@router.get(
    BASE + "/nodes/{node_id}",
    response_model=Row,
    summary="One item of the tree with its path and number of children (INPROOM-348)",
    responses={403: PROBLEM, 404: PROBLEM},
)
def get_node(request: Request, principal: CurrentPrincipal, project_id: uuid.UUID, node_id: uuid.UUID):
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, "project.read", project_id)
        row = load_node(conn, project_id, node_id)
        tree = load_tree(conn, project_id)
        assert tree is not None
        return bodies(conn, access.project, tree, [row], Seen(conn, access.project), paths=True)[0]


@router.get(
    BASE + "/nodes",
    response_model=Page,
    summary="One page of the tree: the items under a parent (the Epics by default), a search, or the removed "
    "items. Never loads the whole tree",
    responses={400: PROBLEM, 403: PROBLEM, 404: PROBLEM, 422: PROBLEM},
)
def list_nodes(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    parent: uuid.UUID | None = None,
    q: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
    kind: Literal["epic", "story", "subtask"] | None = None,
    removed: bool = False,
    cursor: Annotated[str | None, Query(max_length=1000)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
):
    if parent is not None and (q is not None or removed):
        raise ApiError(
            422, "INVALID_QUERY", "Unprocessable", "Search and the removed list cover the whole tree"
        )
    # a kind below the top without a parent: every item of that kind, as a search without text (move targets)
    every_of_kind = parent is None and kind in ("story", "subtask")
    mode = "removed" if removed else "search" if q is not None or every_of_kind else "level"
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, "project.read", project_id)
        project = access.project
        tree = load_tree(conn, project_id)
        if tree is None:
            if parent is not None:
                raise ApiError(404, "BREAKDOWN_NODE_NOT_FOUND", "Not found", "No such breakdown node here")
            return Page(items=[], next_cursor=None).model_dump(mode="json")
        n = breakdown_nodes.c
        if parent is not None:
            up = conn.execute(
                select(n.id).where(n.id == parent, n.tree_id == tree["id"], n.removed_at.is_(None))
            ).first()
            if up is None:
                raise ApiError(404, "BREAKDOWN_NODE_NOT_FOUND", "Not found", "No such breakdown node here")
        where = [n.tree_id == tree["id"], n.removed_at.is_not(None) if removed else n.removed_at.is_(None)]
        if kind:
            where.append(n.kind == kind)
        if mode == "level":
            where.append(n.parent_id == parent if parent else n.parent_id.is_(None))
            order = (n.position, n.created_at, n.id)
        elif mode == "search":
            order = (n.created_at, n.id, n.id)
        else:
            order = (n.removed_at.desc(), n.id, n.id)
        if q is not None:
            pattern = _like(q)
            where.append(
                or_(
                    n.title.ilike(pattern, escape="\\"),
                    n.ref.ilike(pattern, escape="\\"),
                    n.jira_key.ilike(pattern, escape="\\"),
                    n.published_key.ilike(pattern, escape="\\"),
                )
            )
        seen = Seen(conn, project)
        after = _decode(cursor, mode) if cursor else None

        def key(r: dict[str, Any]) -> tuple[Any, ...]:
            if mode == "level":
                return (r["position"], r["created_at"].isoformat(), r["id"])
            if mode == "search":
                return (r["created_at"].isoformat(), r["id"], r["id"])
            return (r["removed_at"].isoformat(), r["id"], r["id"])

        def page_after(last: list[str] | None) -> list[dict[str, Any]]:
            stmt = select(breakdown_nodes).where(*where)
            if last is not None:
                if mode == "level":
                    stmt = stmt.where(
                        tuple_(n.position, n.created_at, n.id)
                        > tuple_(int(last[0]), datetime.fromisoformat(last[1]), uuid.UUID(last[2]))
                    )
                elif mode == "search":
                    stmt = stmt.where(
                        tuple_(n.created_at, n.id)
                        > tuple_(datetime.fromisoformat(last[0]), uuid.UUID(last[1]))
                    )
                else:
                    at, i = datetime.fromisoformat(last[0]), uuid.UUID(last[1])
                    stmt = stmt.where(or_(n.removed_at < at, (n.removed_at == at) & (n.id > i)))
            return [dict(r) for r in conn.execute(stmt.order_by(*order).limit(limit + 1)).mappings()]

        try:
            found: list[dict[str, Any]] = []
            last = after
            while len(found) <= limit:
                batch = page_after(last)
                for r in batch:
                    shown = seen.node(r, r["field_origins"] or {})
                    if q is None or _matches(r, shown, q):
                        found.append(r)
                        if len(found) > limit:
                            break
                if len(batch) <= limit or len(found) > limit:
                    break
                last = [str(k) for k in key(batch[-1])]
        except ValueError as exc:  # a cursor whose values do not parse
            raise ApiError(400, "INVALID_CURSOR", "Bad request", "That cursor is not from this list") from exc
        rows, more = found[:limit], len(found) > limit
        items = bodies(conn, project, tree, rows, seen, paths=mode != "level")
        page = Page(items=items, next_cursor=_encode(mode, key(rows[-1])) if more else None)
        return page.model_dump(mode="json")
