"""Deciding what to do about a change someone made in Jira (INPROOM-340 / story INPROOM-50, agreed 2026-12-20)

A link (INPROOM-339) shows that a published node's issue differs from what INPROOM published. A contributor
decides field by field, naming the exact Jira value they saw by its hash:

- **take**: the node gets Jira's value as a human edit, and there is nothing to send. The description is the
  exception: Jira's text cannot be split back into the node's sections, so the node keeps its own and Jira's
  stands until a section is edited. A parent moves the node when that issue is a node of this tree; otherwise
  Jira's parent stands and the node stays where it is.
Every decision reads the issue from Jira first (INPROOM-343): the value named must be the one Jira holds now,
not only the one the last check saw. A refusal keeps the newer read, so the page shows it.

- **keep**: the node stays as it is. The next review proposes our value, with the value seen as the current
  one, so a further Jira edit is still a conflict when publishing.
- **unlink**: only for an issue that a live read confirms is missing or moved. The next review creates one.

Nothing here writes to Jira. A decision is refused while the tree is in review or being published, and any
approval from before it is stale. A node matched to an existing issue (MIGRATION) is matched again instead.
"""

import hashlib
import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Header, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Connection, func, insert, select, update

from app.api_errors import ApiError, conflict, unprocessable
from app.auth import CurrentPrincipal, Principal
from app.authz import authorize
from app.breakdown import links as rules
from app.breakdown import payload as payloads
from app.breakdown import published
from app.breakdown.contract import CHILD_OF
from app.breakdown.plan import matched
from app.breakdown.seen import Seen
from app.breakdown.validate import validate
from app.connectors.registry import Transports
from app.content import policies
from app.db_schema import breakdown_link_decisions, breakdown_links, breakdown_nodes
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
from app.modules.settings import parse_if_match
from app.tools.jira_write import is_empty

router = APIRouter(tags=["breakdown"])
MAX_TITLE, MAX_TEXT = 300, 2000
Sha = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Difference(BaseModel):
    field: str
    published: Any  # what INPROOM last published, or the Jira value last accepted
    jira: Any  # the value read from Jira
    seen_sha256: str  # names that Jira value in a decision
    choices: list[Literal["take", "keep"]]


class Link(BaseModel):
    node_id: uuid.UUID
    node_version: int
    jira_key: str
    state: Literal["unchecked", "in_sync", "changed", "missing", "moved", "withheld", "unlinked"]
    differences: list[Difference]
    status: str | None  # Jira's status, for information
    moved_to: str | None
    reason: str | None
    checked_at: datetime | None
    withheld: bool = False  # the reader may not see this issue's values now


class LinkDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    choice: Literal["take", "keep"]
    fields: Annotated[dict[str, Sha], Field(min_length=1, max_length=40)]  # {field: seen_sha256}
    reason: Annotated[str, Field(max_length=2000)] | None = None


class Unlink(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Annotated[str, Field(max_length=2000)] | None = None


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def known_value(known: dict[str, Any], baseline: dict[str, Any], field: str) -> Any:
    """What INPROOM takes Jira to hold for a tracked field."""
    if field == "parent":
        key = known["parent"] if "parent" in known else baseline.get("parent")
        return {"key": key} if key else None
    if field == "issuetype":
        return {"id": known["type"] if "type" in known else baseline.get("issuetype")}
    return known["content"].get(field)


def live_value(live: dict[str, Any], field: str) -> Any:
    if field == "parent":
        return {"key": live["parent"]} if live.get("parent") else None
    return live.get(field)


def choices(node: dict[str, Any], field: str, value: Any) -> list[str]:
    if field == "issuetype" or matched(node):
        return []
    return ["take", "keep"] if _takeable(field, value) else ["keep"]


def _takeable(field: str, value: Any) -> bool:
    if field in ("description", "parent"):
        return True
    if field == "summary":
        return isinstance(value, str) and 1 <= len(value.strip()) <= MAX_TITLE
    if is_empty(value):
        return True
    if isinstance(value, bool):
        return False
    return isinstance(value, int | float) or (isinstance(value, str) and len(value) <= MAX_TEXT)


def hidden(conn: Connection, project: dict[str, Any], node: dict[str, Any], link: dict[str, Any], seen: Seen):
    """Why the reader may not see this issue's values now, or None."""
    if reason := seen.why_not(node["source_refs"]):
        return reason
    if policies.exceeds(conn, "jira", link["source_id"], project["id"]):
        return "the Jira source is classified above the project's limit"
    return None


def link_body(
    node: dict[str, Any], link: dict[str, Any], known: dict[str, Any] | None, why: str | None
) -> dict[str, Any]:
    differences = []
    if why is None and link["live"] is not None and known is not None:
        for field in link["differences"]:
            value = live_value(link["live"], field)
            differences.append(
                Difference(
                    field=field,
                    published=known_value(known, link["baseline"] or {}, field),
                    jira=value,
                    seen_sha256=digest(value),
                    choices=choices(node, field, value),
                )
            )
    return Link(
        node_id=node["id"],
        node_version=node["version"],
        jira_key=link["jira_key"],
        state=link["state"],
        differences=differences,
        status=link["live_status"] if why is None else None,
        moved_to=link["moved_to"] if why is None else None,
        reason=why or link["reason"],
        checked_at=link["checked_at"],
        withheld=why is not None,
    ).model_dump(mode="json")


def _load(
    conn: Connection,
    request: Request,
    principal: Principal,
    project_id: uuid.UUID,
    node_id: uuid.UUID,
    v: int,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    """(project, node, link, target) locked for a decision, or why it cannot be made."""
    access = authorize(conn, principal, request, EDIT, project_id, lock="no_key")
    _writable(access.project)
    ensure_editable(conn, project_id)
    node = load_node(conn, project_id, node_id, lock=True)
    tree = load_tree(conn, project_id)
    target = target_of(conn, access.project, tree["jira_source_id"] if tree else None)
    seen = Seen(conn, access.project)
    _stale(node, v, target, seen)
    link = (
        conn.execute(select(breakdown_links).where(breakdown_links.c.node_id == node_id).with_for_update())
        .mappings()
        .first()
    )
    if link is None or link["state"] == "unlinked" or not node["published_key"]:
        raise ApiError(404, "LINK_NOT_FOUND", "Not found", "This node is not linked to a Jira issue")
    if matched(node):
        raise conflict(
            "MATCH_DECIDES",
            f"{link['jira_key']} is an existing issue this node was matched to: scan Jira and match it again",
        )
    if why := hidden(conn, access.project, node, dict(link), seen):
        raise conflict("LINK_WITHHELD", f"You may not see this issue's values now: {why}")
    return access.project, node, dict(link), target


def _place(parent: dict[str, Any] | None) -> dict[str, Any] | None:
    """The parent as the next review's payload names it: by its issue's key once it has one."""
    if parent is None:
        return None
    key = parent["jira_key"] if matched(parent) else parent["published_key"]
    return {"key": key} if key else {"ref": parent["ref"]}


def _take(
    conn: Connection, node: dict[str, Any], field: str, value: Any, nodes: dict[Any, dict[str, Any]]
) -> tuple[dict[str, Any], Any]:
    """(the node's changed columns, our value for the field after it)."""
    if not _takeable(field, value):
        raise unprocessable(
            "VALUE_NOT_SUPPORTED",
            f"Jira's {field} is not plain text that fits the node: keep ours, or change it in Jira",
        )
    if field == "summary":
        return {"title": value.strip()}, value.strip()
    if field == "description":
        return {}, payloads.description(node["fields"] or {})
    if field == "parent":
        wanted = CHILD_OF[node["kind"]]
        key = (value or {}).get("key")
        to = next(
            (n for n in nodes.values() if n["kind"] == wanted and key in (n["published_key"], n["jira_key"])),
            None,
        )
        if key is None or to is None:  # outside this breakdown: Jira's stands, the node stays
            return {}, _place(nodes.get(node["parent_id"]))
        siblings = [n["position"] for n in nodes.values() if n["parent_id"] == to["id"]]
        return {"parent_id": to["id"], "position": max(siblings, default=-1) + 1}, _place(to)
    fields = dict(node["fields"] or {})
    extra = dict(fields.get("jira_fields") or {})
    if is_empty(value):
        extra.pop(field, None)
        ours = None
    else:
        ours = str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)
        extra[field] = ours
    fields["jira_fields"] = extra
    origins = {**(node["field_origins"] or {}), "jira_fields": "user"}
    return {"fields": fields, "field_origins": origins}, ours


def _relink(conn: Connection, node: dict[str, Any], link: dict[str, Any]) -> dict[str, Any]:
    """Compare again with what is known after the decision, without reading Jira."""
    known = published.issued(conn, [node])[node["id"]]
    place = rules.expected(known, link["baseline"] or {}, link["live"])
    left = rules.differences(known["content"], place, link["live"])
    values = {"state": "changed" if left else "in_sync", "differences": left}
    conn.execute(
        update(breakdown_links)
        .where(breakdown_links.c.id == link["id"])
        .values(**values, updated_at=func.clock_timestamp())  # a check under way is out of date
    )
    return link_body(node, link | values, known, None)


@router.post(
    BASE + "/nodes/{node_id}/link/decisions",
    response_model=Link,
    summary="Decide about changes made in Jira to a published node's issue, field by field: take Jira's "
    "value, or keep ours (proposed by the next review). Each field names the Jira value seen by its "
    "seen_sha256, which must be what Jira holds now: Jira is read first. Never writes to Jira. Contributors",
    responses={s: PROBLEM for s in (400, 403, 404, 409, 412, 422, 428, 503)},
)
def decide_link(
    request: Request,
    principal: CurrentPrincipal,
    transports: Transports,
    project_id: uuid.UUID,
    node_id: uuid.UUID,
    payload: Annotated[LinkDecision, Body()],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    expected = parse_if_match(if_match, "node")

    def handler(conn: Connection) -> tuple[int, dict[str, Any]]:
        _, node, cached, target = _load(conn, request, principal, project_id, node_id, expected)
        # INPROOM-343: what Jira holds now, not what the last check saw. Any doubt is 503: nothing is decided
        known = published.issued(conn, [node])[node_id]
        with jira_reader(request, principal, transports, project_id, cached["source_id"]) as read:
            now = read(cached, known)
        link = cached | now
        try:
            return _decide(conn, node, link, target, payload)
        except ApiError as exc:
            if any(link[k] != cached[k] for k in now):  # keep what Jira holds now, for the page to show
                raise Refreshed(cached, now, exc) from None
            raise

    def _decide(
        conn: Connection, node: dict[str, Any], link: dict[str, Any], target: Any, payload: LinkDecision
    ) -> tuple[int, dict[str, Any]]:
        conn.execute(
            update(breakdown_links)
            .where(breakdown_links.c.id == link["id"])
            .values(**{k: link[k] for k in LINK_VALUES if k in link}, checked_at=func.now())
        )
        if link["state"] != "changed":
            raise conflict("NO_DIFFERENCE", f"{link['jira_key']} is {link['state']}: nothing to decide")
        if "issuetype" in payload.fields:
            raise unprocessable(
                "FIX_IN_JIRA", "A changed issue type is put back in Jira: changing it here could lose fields"
            )
        for field, seen_sha in payload.fields.items():
            value = live_value(link["live"], field)
            if field not in link["differences"]:
                raise conflict("NO_DIFFERENCE", f"{field} does not differ from Jira")
            if digest(value) != seen_sha:
                raise ApiError(
                    409,
                    "REMOTE_CHANGED_AGAIN",
                    "Conflict",
                    f"{field} changed in Jira again since you saw it: compare and decide again",
                    field=field,
                    jira=value,
                    seen_sha256=digest(value),
                )
        nodes = {n["id"]: n for n in load_nodes(conn, node["tree_id"])}
        row = dict(node)
        for field in sorted(payload.fields):
            value, ours = live_value(link["live"], field), None
            if payload.choice == "take":
                changes, ours = _take(conn, row, field, value, nodes)
                row |= changes
            conn.execute(
                insert(breakdown_link_decisions).values(
                    tenant_id=principal.tenant_id,
                    project_id=project_id,
                    node_id=node_id,
                    jira_key=link["jira_key"],
                    choice=payload.choice,
                    field=field,
                    seen=value,
                    ours=ours,
                    reason=payload.reason,
                    created_by=principal.user_id,
                )
            )
        columns = ("title", "fields", "field_origins", "parent_id", "position")
        edited = {c: row[c] for c in columns if row[c] != node[c]}
        conn.execute(
            update(breakdown_nodes)
            .where(breakdown_nodes.c.id == node_id)
            .values(
                **edited,
                validation=validate(node["kind"], row["fields"] or {}, target),
                revision=node["revision"] + (1 if edited else 0),
                version=node["version"] + 1,
                updated_by=principal.user_id,
                updated_at=func.now(),
            )
        )
        node = load_node(conn, project_id, node_id)
        if edited:
            write_revision(conn, principal, node, "jira_taken")
        _record(
            conn,
            principal,
            request,
            "breakdown.link.decided",
            project_id,
            "breakdown_node",
            node_id,
            {"choice": payload.choice, "fields": sorted(payload.fields), "jira_key": link["jira_key"]},
        )
        return 200, _relink(conn, node, link)

    path = (BASE + "/nodes/{node_id}/link/decisions").format(project_id=project_id, node_id=node_id)
    fingerprint = request_fingerprint("POST", path, payload.model_dump(mode="json") | {"v": expected})
    try:
        return run_idempotent(principal.tenant_id, idempotency_key, fingerprint, handler)
    except Refreshed as refreshed:  # the refusal rolled back: record the newer read on its own
        refreshed.record(principal.tenant_id)
        raise refreshed.error from None


LINK_VALUES = ("state", "issue_id", "baseline", "live", "differences", "live_updated", "live_status")
LINK_VALUES += ("moved_to", "reason")


class Refreshed(Exception):
    """A decision refused because Jira changed since the last check, with what Jira holds now."""

    def __init__(self, cached: dict[str, Any], now: dict[str, Any], error: ApiError):
        self.cached, self.now, self.error = cached, now, error

    def record(self, tenant_id: uuid.UUID) -> None:
        from app.db import tenant_session

        li = breakdown_links.c
        with tenant_session(tenant_id) as conn:
            conn.execute(
                update(breakdown_links)
                # unless someone else changed the link meanwhile (a check, a decision, publishing)
                .where(li.id == self.cached["id"], li.updated_at == self.cached["updated_at"])
                .values(
                    **{k: self.now[k] for k in LINK_VALUES if k in self.now},
                    checked_at=func.now(),
                    updated_at=func.clock_timestamp(),
                )
            )


@router.post(
    BASE + "/nodes/{node_id}/link/unlink",
    response_model=Link,
    summary="Drop a node's link to an issue that Jira confirms, now, is missing or moved. The next approved "
    "review creates it as a new issue. Never writes to Jira. Contributors",
    responses={s: PROBLEM for s in (400, 403, 404, 409, 412, 422, 428, 503)},
)
def unlink(
    request: Request,
    principal: CurrentPrincipal,
    transports: Transports,
    project_id: uuid.UUID,
    node_id: uuid.UUID,
    payload: Annotated[Unlink, Body()],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    expected = parse_if_match(if_match, "node")

    def handler(conn: Connection) -> tuple[int, dict[str, Any]]:
        _, node, link, _ = _load(conn, request, principal, project_id, node_id, expected)
        known = published.issued(conn, [node])[node_id]
        with jira_reader(request, principal, transports, project_id, link["source_id"]) as read:
            now = read(link, known)
        if now["state"] not in ("missing", "moved"):
            raise conflict(
                "ISSUE_STILL_LINKED",
                f"{link['jira_key']} is still in Jira: unlinking it would create a second issue",
            )
        conn.execute(
            insert(breakdown_link_decisions).values(
                tenant_id=principal.tenant_id,
                project_id=project_id,
                node_id=node_id,
                jira_key=link["jira_key"],
                choice="unlink",
                reason=payload.reason,
                created_by=principal.user_id,
            )
        )
        values = now | {"state": "unlinked"}
        conn.execute(
            update(breakdown_links)
            .where(breakdown_links.c.id == link["id"])
            .values(**values, checked_at=func.now(), updated_at=func.clock_timestamp())
        )
        conn.execute(
            update(breakdown_nodes)
            .where(breakdown_nodes.c.id == node_id)
            .values(
                published_key=None,
                published_at=None,
                published_run_id=None,
                version=node["version"] + 1,
                updated_by=principal.user_id,
                updated_at=func.now(),
            )
        )
        _record(
            conn,
            principal,
            request,
            "breakdown.link.unlinked",
            project_id,
            "breakdown_node",
            node_id,
            {"jira_key": link["jira_key"], "was": now["state"]},
        )
        return 200, link_body(load_node(conn, project_id, node_id), link | values, None, None)

    path = (BASE + "/nodes/{node_id}/link/unlink").format(project_id=project_id, node_id=node_id)
    fingerprint = request_fingerprint("POST", path, payload.model_dump(mode="json") | {"v": expected})
    return run_idempotent(principal.tenant_id, idempotency_key, fingerprint, handler)


@contextmanager
def jira_reader(
    request: Request,
    principal: Principal,
    transports: dict[str, Any],
    project_id: uuid.UUID,
    source_id: uuid.UUID,
) -> Iterator[Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]]:
    """Gives `read(link, known)`: the link as Jira answers now. Any doubt is 503: nothing is unlinked or
    removed on a guess."""
    from app.connectors.base import ProviderError
    from app.tools import writes
    from app.tools.jira_write import JiraWrite
    from app.tools.reads import Call

    down = ("TOOL_PROVIDER_UNAVAILABLE", "Jira cannot be checked")
    try:
        call = Call(request, principal, project_id, transports)
        provider, source = JiraWrite._open(call, {"source_id": source_id})
    except (writes.NotSent, writes.Refused) as exc:
        raise ApiError(503, *down, str(exc)) from None

    def read(link: dict[str, Any], known: dict[str, Any]) -> dict[str, Any]:
        issue = provider.get_issue(link["jira_key"], sorted({*rules.ALWAYS, *known["content"]}))
        return rules.judge(link, known, source, issue)

    try:
        provider.get_project(source["jira_key"])  # an account that lost the project sees nothing: no proof
        yield read
    except ProviderError as exc:
        raise ApiError(503, *down, str(exc)) from None
    finally:
        provider.close()
