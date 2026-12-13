"""Evidence and audit query and export (INPROOM-300 / story INPROOM-45, agreed 2026-12-13).

`audit.read` holders find and read evidence chains and audit events, for one project (project admins and
auditors) or the whole tenant (tenant admins and auditors), and export them as streamed NDJSON over a bounded
range. Nothing here changes anything except the audit of each export:
- `audit.export` before the stream starts (scope, kind, range);
- `audit.exported` when it ends (count and the SHA-256 of every line before the trailer).
An export cut off midway has the first event without the second, and its file has no trailer.

Pages are newest first, with signed cursors bound to their scope and kind. Every chain is returned with its
integrity, recomputed now (app.evidence.ledger.integrity).
"""

import base64
import hashlib
import hmac
import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import Connection, and_, exists, func, literal, or_, select, union_all

from app import audit
from app.api_errors import ApiError
from app.auth import CurrentPrincipal, Principal
from app.authz import authorize, require_tenant
from app.db import tenant_session
from app.db_schema import audit_events, evidence_records, process_effects, process_instances
from app.evidence import ledger
from app.modules import audit_retention

router = APIRouter(tags=["audit"])
PROBLEM = {"description": "problem+json"}
MAX_RANGE = timedelta(days=93)
EXPORT_PAGE = 500
NDJSON = "application/x-ndjson"


# ---------------------------------------------------------------- models


class Integrity(BaseModel):
    ok: bool
    problems: list[str]


class EvidenceRow(BaseModel):
    seq: int
    kind: str
    actor: dict[str, Any]
    payload: dict[str, Any]
    prev_sha256: str
    sha256: str
    recorded_at: datetime


class ChainSummary(BaseModel):
    chain: str
    project_id: uuid.UUID
    instance_id: uuid.UUID
    tool: str | None
    proposal: dict[str, Any] | None
    status: str | None  # the effect ledger's status of the write
    first_at: datetime
    last_at: datetime
    rows: int
    integrity: Integrity


class Chain(ChainSummary):
    records: list[EvidenceRow]


class ChainPage(BaseModel):
    items: list[ChainSummary]
    next_cursor: str | None


class AuditEvent(BaseModel):
    id: uuid.UUID
    occurred_at: datetime
    project_id: uuid.UUID | None
    actor_id: str
    action: str
    target_type: str
    target_id: str | None
    outcome: str
    reason: str | None
    payload_sha256: str | None
    trace_id: str | None


class AuditPage(BaseModel):
    items: list[AuditEvent]
    next_cursor: str | None


Outcome = Literal["started", "succeeded", "failed", "not_sent", "unknown", "settled"]
Limit = Annotated[int, Query(ge=1, le=100)]
From = Annotated[datetime | None, Query(alias="from", description="ISO 8601 with a time zone; inclusive")]
To = Annotated[datetime | None, Query(alias="to", description="ISO 8601 with a time zone; exclusive")]


# ---------------------------------------------------------------- ranges and cursors


def _aware(name: str, value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        raise ApiError(
            422,
            "EXPORT_RANGE_INVALID",
            "Invalid range",
            f"`{name}` needs a time zone (for example Z or +05:30)",
        )
    return value


def _range(
    start: datetime | None, end: datetime | None, *, export: bool
) -> tuple[datetime | None, datetime | None]:
    start, end = _aware("from", start), _aware("to", end)
    if export and (start is None or end is None):
        raise ApiError(422, "EXPORT_RANGE_INVALID", "Invalid range", "an export needs both `from` and `to`")
    if start is not None and end is not None:
        if start >= end:
            raise ApiError(422, "EXPORT_RANGE_INVALID", "Invalid range", "`from` must be before `to`")
        if export and end - start > MAX_RANGE:
            raise ApiError(
                422,
                "EXPORT_RANGE_INVALID",
                "Invalid range",
                f"an export covers at most {MAX_RANGE.days} days; split it into several",
                max_days=MAX_RANGE.days,
            )
    return start, end


def _key() -> bytes:
    from app.connectors import vault

    current, keys = vault.keyring()
    return hashlib.sha256(b"inproom:audit-cursor:" + keys[current]).digest()


def encode_cursor(scope: str, kind: str, at: datetime, last: str) -> str:
    body = json.dumps({"s": scope, "k": kind, "a": at.isoformat(), "l": last}, separators=(",", ":"))
    mac = hmac.new(_key(), body.encode(), hashlib.sha256).hexdigest()[:32]
    return base64.urlsafe_b64encode(f"{body}|{mac}".encode()).decode().rstrip("=")


def decode_cursor(token: str, scope: str, kind: str) -> tuple[datetime, str]:
    invalid = ApiError(422, "CURSOR_INVALID", "Invalid cursor", "use the next_cursor of a previous page")
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode()
        body, _, mac = raw.rpartition("|")
        expected = hmac.new(_key(), body.encode(), hashlib.sha256).hexdigest()[:32]
        data = json.loads(body)
        at = datetime.fromisoformat(data["a"])
    except (ValueError, UnicodeDecodeError, KeyError, TypeError) as exc:
        raise invalid from exc
    if not hmac.compare_digest(mac, expected) or data.get("s") != scope or data.get("k") != kind:
        raise invalid
    return at, str(data["l"])


# ---------------------------------------------------------------- chains


@dataclass(frozen=True)
class ChainScope:
    """Which chains a query covers: the tenant's, or one project's, instance's or tool's, or one chain."""

    tenant: uuid.UUID
    project: uuid.UUID | None = None
    instance: uuid.UUID | None = None
    tool: str | None = None
    chain: str | None = None


def _chain_filter(
    tenant: uuid.UUID,
    project: uuid.UUID | None,
    instance: uuid.UUID | None,
    tool: str | None,
) -> ChainScope:
    return ChainScope(tenant, project, instance, tool)


def _recorded(conn: Connection, scope: ChainScope) -> Any:
    """Chain heads from the evidence itself."""
    e = evidence_records.c
    where = [e.tenant_id == scope.tenant]
    if scope.project is not None:
        where.append(e.project_id == scope.project)
    if scope.instance is not None:
        where.append(e.instance_id == scope.instance)
    if scope.tool is not None:
        where.append(e.chain.like("write:%:" + scope.tool.replace("%", "").replace("_", r"\_"), escape="\\"))
    if scope.chain is not None:
        where.append(e.chain == scope.chain)
    return (
        select(
            e.chain,
            e.project_id,
            e.instance_id,
            func.min(e.recorded_at).label("first_at"),
            func.max(e.recorded_at).label("last_at"),
            func.count().label("rows"),
        )
        .where(*where)
        .group_by(e.chain, e.project_id, e.instance_id)
    )


def _unrecorded(conn: Connection, scope: ChainScope) -> Any:
    """Tool writes in the effect ledger with no evidence at all (INPROOM-303): each is listed as a chain with
    no rows, whose integrity reports the gap. A write older than the tenant's retention cutoff is left out:
    its chain was purged by retention, which keeps the effect ledger."""
    e, f, i = evidence_records.c, process_effects.c, process_instances.c
    when = func.coalesce(f.finished_at, f.sent_at, f.created_at)
    years = audit_retention.retention_years(conn, scope.tenant).retention_years
    where = [
        f.tenant_id == scope.tenant,
        f.tool.is_not(None),
        when >= audit_retention.cutoff(datetime.now(UTC), years),
        ~exists().where(e.tenant_id == scope.tenant, e.chain == f.key),
    ]
    if scope.project is not None:
        where.append(i.project_id == scope.project)
    if scope.instance is not None:
        where.append(f.instance_id == scope.instance)
    if scope.tool is not None:
        where.append(f.tool == scope.tool)
    if scope.chain is not None:
        where.append(f.key == scope.chain)
    return (
        select(
            f.key.label("chain"),
            i.project_id,
            f.instance_id,
            when.label("first_at"),
            when.label("last_at"),
            literal(0).label("rows"),
        )
        .select_from(process_effects.join(process_instances, i.id == f.instance_id))
        .where(*where)
    )


def _chains(
    conn: Connection,
    tenant: uuid.UUID,
    scope: ChainScope,
    status: str | None,
    start: datetime | None,
    end: datetime | None,
    after: tuple[datetime, str] | None,
    limit: int,
) -> list[dict[str, Any]]:
    """Chain heads (newest last activity first): chain, project, instance, first and last time, rows. Writes
    whose evidence is wholly missing are included, with no rows."""
    f = process_effects.c
    heads = union_all(_recorded(conn, scope), _unrecorded(conn, scope)).subquery()
    h = heads.c
    where = []
    if start is not None:
        where.append(h.last_at >= start)
    if end is not None:
        where.append(h.last_at < end)
    if after is not None:
        where.append(or_(h.last_at < after[0], and_(h.last_at == after[0], h.chain < after[1])))
    if status is not None:
        where.append(h.chain.in_(select(f.key).where(f.tenant_id == tenant, f.status == status)))
    stmt = select(heads).where(*where).order_by(h.last_at.desc(), h.chain.desc()).limit(limit)
    return [dict(r) for r in conn.execute(stmt).mappings()]


def _assemble(conn: Connection, tenant: uuid.UUID, heads: list[dict[str, Any]], records: bool) -> list[dict]:
    if not heads:
        return []
    e, f = evidence_records.c, process_effects.c
    keys = [h["chain"] for h in heads]
    rows: dict[str, list[dict[str, Any]]] = {k: [] for k in keys}
    stmt = select(evidence_records).where(e.tenant_id == tenant, e.chain.in_(keys)).order_by(e.chain, e.seq)
    for r in conn.execute(stmt).mappings():
        rows[r["chain"]].append(dict(r))
    effects = {
        r["key"]: dict(r)
        for r in conn.execute(
            select(f.key, f.status, f.sends, f.tool, f.result, f.error).where(
                f.tenant_id == tenant, f.key.in_(keys)
            )
        ).mappings()
    }
    out = []
    for h in heads:
        chain_rows, effect = rows[h["chain"]], effects.get(h["chain"])
        proposal = next((r["payload"] for r in chain_rows if r["kind"] == "proposal"), None)
        item = h | {
            "tool": effect["tool"] if effect else h["chain"].rsplit(":", 1)[-1],
            "proposal": (
                {k: proposal.get(k) for k in ("entry", "version", "sha256")} if proposal is not None else None
            ),
            "status": effect["status"] if effect else None,
            "integrity": ledger.integrity(chain_rows, effect),
        }
        if records:
            item["records"] = [
                {k: r[k] for k in ("seq", "kind", "actor", "payload", "prev_sha256", "sha256", "recorded_at")}
                for r in chain_rows
            ]
        out.append(item)
    return out


def _chain_page(
    conn: Connection,
    scope: str,
    where: ChainScope,
    tenant: uuid.UUID,
    status: str | None,
    start: datetime | None,
    end: datetime | None,
    cursor: str | None,
    limit: int,
) -> ChainPage:
    after = decode_cursor(cursor, scope, "evidence") if cursor else None
    heads = _chains(conn, tenant, where, status, start, end, after, limit + 1)
    more = len(heads) > limit
    heads = heads[:limit]
    items = _assemble(conn, tenant, heads, records=False)
    nxt = encode_cursor(scope, "evidence", heads[-1]["last_at"], heads[-1]["chain"]) if more else None
    return ChainPage(items=[ChainSummary(**i) for i in items], next_cursor=nxt)


# ---------------------------------------------------------------- audit events


def _event_filter(
    tenant: uuid.UUID,
    project: uuid.UUID | None,
    action: str | None,
    outcome: str | None,
    actor: str | None,
    start: datetime | None,
    end: datetime | None,
) -> list[Any]:
    a = audit_events.c
    where = [a.tenant_id == tenant]
    if project is not None:
        where.append(a.project_id == project)
    if action:
        if action.endswith(".*"):
            prefix = action[:-1].replace("%", "").replace("_", r"\_")
            where.append(a.action.like(prefix + "%", escape="\\"))
        else:
            where.append(a.action == action)
    if outcome:
        where.append(a.outcome == outcome)
    if actor:
        where.append(a.actor_id == actor)
    if start is not None:
        where.append(a.occurred_at >= start)
    if end is not None:
        where.append(a.occurred_at < end)
    return where


def _events(
    conn: Connection, where: list[Any], after: tuple[datetime, str] | None, limit: int
) -> list[dict[str, Any]]:
    a = audit_events.c
    stmt = select(audit_events).where(*where)
    if after is not None:
        stmt = stmt.where(
            or_(a.occurred_at < after[0], and_(a.occurred_at == after[0], a.id < uuid.UUID(after[1])))
        )
    stmt = stmt.order_by(a.occurred_at.desc(), a.id.desc()).limit(limit)
    return [dict(r) for r in conn.execute(stmt).mappings()]


def _event_page(conn: Connection, scope: str, where: list[Any], cursor: str | None, limit: int) -> AuditPage:
    if cursor:
        at, last = decode_cursor(cursor, scope, "audit")
        try:
            uuid.UUID(last)
        except ValueError:
            raise ApiError(
                422, "CURSOR_INVALID", "Invalid cursor", "use the next_cursor of a previous page"
            ) from None
        after: tuple[datetime, str] | None = (at, last)
    else:
        after = None
    rows = _events(conn, where, after, limit + 1)
    more = len(rows) > limit
    rows = rows[:limit]
    nxt = encode_cursor(scope, "audit", rows[-1]["occurred_at"], str(rows[-1]["id"])) if more else None
    return AuditPage(items=[AuditEvent(**_event(r)) for r in rows], next_cursor=nxt)


def _event(r: dict[str, Any]) -> dict[str, Any]:
    return {k: r[k] for k in AuditEvent.model_fields}


# ---------------------------------------------------------------- exports


def _jsonl(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str) + "\n"


def _export(
    request: Request,
    principal: Principal,
    *,
    scope: str,
    project_id: uuid.UUID | None,
    kind: str,
    start: datetime,
    end: datetime,
    pages: Any,
) -> StreamingResponse:
    """Audit the export, then stream it: a header line, one line per item, and a trailer with the count and
    the SHA-256 of every line before it. `pages(conn)` yields lists of items, in one consistent snapshot."""
    export_id = uuid.uuid4()
    trace = getattr(request.state, "trace_id", None)
    meta = {
        "export": str(export_id),
        "scope": scope,
        "kind": kind,
        "from": start.isoformat(),
        "to": end.isoformat(),
    }
    with tenant_session(principal.tenant_id) as conn:
        audit.record(
            conn,
            principal,
            "audit.export",
            "tenant" if project_id is None else "project",
            str(project_id) if project_id else str(principal.tenant_id),
            trace_id=trace,
            payload=meta,
            project_id=project_id,
            reason=f"{kind} {start.isoformat()} to {end.isoformat()} (export {export_id})",
        )

    def body() -> Iterator[bytes]:
        digest, count = hashlib.sha256(), 0
        header = _jsonl(meta | {"generated_at": datetime.now(UTC).isoformat()})
        digest.update(header.encode())
        yield header.encode()
        with tenant_session(principal.tenant_id, consistent=True) as conn:
            for page in pages(conn):
                for item in page:
                    line = _jsonl(item).encode()
                    digest.update(line)
                    count += 1
                    yield line
        trailer = {"export": str(export_id), "count": count, "sha256": digest.hexdigest()}
        yield _jsonl(trailer).encode()
        audit.record_standalone(
            principal,
            "audit.exported",
            "tenant" if project_id is None else "project",
            str(project_id) if project_id else str(principal.tenant_id),
            outcome="SUCCESS",
            trace_id=trace,
            reason=f"{kind}: {count} lines, sha256 {trailer['sha256']} (export {export_id})",
            project_id=project_id,
        )

    return StreamingResponse(body(), media_type=NDJSON, headers={"X-Export-Id": str(export_id)})


def _chain_pages(tenant: uuid.UUID, where: ChainScope, status: str | None, start: datetime, end: datetime):
    def pages(conn: Connection) -> Iterator[list[dict[str, Any]]]:
        after = None
        while True:
            heads = _chains(conn, tenant, where, status, start, end, after, EXPORT_PAGE)
            if not heads:
                return
            yield _assemble(conn, tenant, heads, records=True)
            if len(heads) < EXPORT_PAGE:
                return
            after = (heads[-1]["last_at"], heads[-1]["chain"])

    return pages


def _event_pages(where: list[Any]):
    def pages(conn: Connection) -> Iterator[list[dict[str, Any]]]:
        after = None
        while True:
            rows = _events(conn, where, after, EXPORT_PAGE)
            if not rows:
                return
            yield [_event(r) for r in rows]
            if len(rows) < EXPORT_PAGE:
                return
            after = (rows[-1]["occurred_at"], str(rows[-1]["id"]))

    return pages


# ---------------------------------------------------------------- project routes

PROJECT = "/v1/projects/{project_id}"
EXPORT_DOC = {200: {"content": {NDJSON: {}}, "description": "NDJSON: a header, one line per item, a trailer"}}


def _project(request: Request, principal: Principal, project_id: uuid.UUID) -> None:
    with tenant_session(principal.tenant_id) as conn:
        authorize(conn, principal, request, "audit.read", project_id)


@router.get(
    PROJECT + "/evidence",
    response_model=ChainPage,
    summary="Evidence chains of the project's external mutations, newest first. Project admins and auditors",
    responses={403: PROBLEM, 404: PROBLEM, 422: PROBLEM},
)
def list_chains(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    instance: uuid.UUID | None = None,
    tool: str | None = None,
    status: Outcome | None = None,
    start: From = None,
    end: To = None,
    limit: Limit = 50,
    cursor: str | None = None,
) -> ChainPage:
    with tenant_session(principal.tenant_id) as conn:
        authorize(conn, principal, request, "audit.read", project_id)
        start, end = _range(start, end, export=False)
        where = _chain_filter(principal.tenant_id, project_id, instance, tool)
        return _chain_page(
            conn, str(project_id), where, principal.tenant_id, status, start, end, cursor, limit
        )


@router.get(
    PROJECT + "/evidence/export",
    summary="Export the project's evidence chains as NDJSON (at most 93 days). Audited",
    responses={**EXPORT_DOC, 403: PROBLEM, 404: PROBLEM, 422: PROBLEM},
    response_class=StreamingResponse,
)
def export_chains(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    start: From = None,
    end: To = None,
    instance: uuid.UUID | None = None,
    tool: str | None = None,
    status: Outcome | None = None,
) -> StreamingResponse:
    _project(request, principal, project_id)
    start, end = _range(start, end, export=True)
    where = _chain_filter(principal.tenant_id, project_id, instance, tool)
    assert start is not None and end is not None
    return _export(
        request,
        principal,
        scope=str(project_id),
        project_id=project_id,
        kind="evidence",
        start=start,
        end=end,
        pages=_chain_pages(principal.tenant_id, where, status, start, end),
    )


@router.get(
    PROJECT + "/evidence/{chain}",
    response_model=Chain,
    summary="One evidence chain, every record, and its integrity recomputed now. Project admins and auditors",
    responses={403: PROBLEM, 404: PROBLEM},
)
def get_chain(request: Request, principal: CurrentPrincipal, project_id: uuid.UUID, chain: str) -> Chain:
    with tenant_session(principal.tenant_id) as conn:
        authorize(conn, principal, request, "audit.read", project_id)
        scope = ChainScope(principal.tenant_id, project_id, chain=chain)
        head = _chains(conn, principal.tenant_id, scope, None, None, None, None, 1)
        if not head:
            raise ApiError(404, "EVIDENCE_NOT_FOUND", "Evidence not found", f"No evidence chain {chain} here")
        return Chain(**_assemble(conn, principal.tenant_id, head, records=True)[0])


@router.get(
    PROJECT + "/audit-events",
    response_model=AuditPage,
    summary="The project's audit events, newest first. Project admins and auditors",
    responses={403: PROBLEM, 404: PROBLEM, 422: PROBLEM},
)
def list_project_events(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    action: str | None = Query(None, description="An action, or a prefix such as `tool.*`"),
    outcome: Literal["SUCCESS", "DENIED", "FAILED"] | None = None,
    actor: str | None = None,
    start: From = None,
    end: To = None,
    limit: Limit = 50,
    cursor: str | None = None,
) -> AuditPage:
    with tenant_session(principal.tenant_id) as conn:
        authorize(conn, principal, request, "audit.read", project_id)
        start, end = _range(start, end, export=False)
        where = _event_filter(principal.tenant_id, project_id, action, outcome, actor, start, end)
        return _event_page(conn, str(project_id), where, cursor, limit)


@router.get(
    PROJECT + "/audit-events/export",
    summary="Export the project's audit events as NDJSON (at most 93 days). Audited",
    responses={**EXPORT_DOC, 403: PROBLEM, 404: PROBLEM, 422: PROBLEM},
    response_class=StreamingResponse,
)
def export_project_events(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    start: From = None,
    end: To = None,
    action: str | None = None,
    outcome: Literal["SUCCESS", "DENIED", "FAILED"] | None = None,
    actor: str | None = None,
) -> StreamingResponse:
    _project(request, principal, project_id)
    start, end = _range(start, end, export=True)
    where = _event_filter(principal.tenant_id, project_id, action, outcome, actor, start, end)
    assert start is not None and end is not None
    return _export(
        request,
        principal,
        scope=str(project_id),
        project_id=project_id,
        kind="audit",
        start=start,
        end=end,
        pages=_event_pages(where),
    )


# ---------------------------------------------------------------- tenant routes


@router.get(
    "/v1/evidence/export",
    summary="Export the tenant's evidence chains as NDJSON (at most 93 days). Tenant admins, auditors",
    responses={**EXPORT_DOC, 403: PROBLEM, 422: PROBLEM},
    response_class=StreamingResponse,
)
def export_tenant_chains(
    request: Request,
    principal: CurrentPrincipal,
    start: From = None,
    end: To = None,
    tool: str | None = None,
    status: Outcome | None = None,
) -> StreamingResponse:
    require_tenant(principal, "audit.read", request, target_type="tenant")
    start, end = _range(start, end, export=True)
    where = _chain_filter(principal.tenant_id, None, None, tool)
    assert start is not None and end is not None
    return _export(
        request,
        principal,
        scope="tenant",
        project_id=None,
        kind="evidence",
        start=start,
        end=end,
        pages=_chain_pages(principal.tenant_id, where, status, start, end),
    )


@router.get(
    "/v1/audit-events",
    response_model=AuditPage,
    summary="The tenant's audit events, newest first. Tenant admins and auditors",
    responses={403: PROBLEM, 422: PROBLEM},
)
def list_tenant_events(
    request: Request,
    principal: CurrentPrincipal,
    action: str | None = Query(None, description="An action, or a prefix such as `tool.*`"),
    outcome: Literal["SUCCESS", "DENIED", "FAILED"] | None = None,
    actor: str | None = None,
    project: uuid.UUID | None = None,
    start: From = None,
    end: To = None,
    limit: Limit = 50,
    cursor: str | None = None,
) -> AuditPage:
    require_tenant(principal, "audit.read", request, target_type="tenant")
    start, end = _range(start, end, export=False)
    with tenant_session(principal.tenant_id) as conn:
        where = _event_filter(principal.tenant_id, project, action, outcome, actor, start, end)
        return _event_page(conn, "tenant", where, cursor, limit)


@router.get(
    "/v1/audit-events/export",
    summary="Export the tenant's audit events as NDJSON (at most 93 days). Tenant admins, auditors",
    responses={**EXPORT_DOC, 403: PROBLEM, 422: PROBLEM},
    response_class=StreamingResponse,
)
def export_tenant_events(
    request: Request,
    principal: CurrentPrincipal,
    start: From = None,
    end: To = None,
    action: str | None = None,
    outcome: Literal["SUCCESS", "DENIED", "FAILED"] | None = None,
    actor: str | None = None,
    project: uuid.UUID | None = None,
) -> StreamingResponse:
    require_tenant(principal, "audit.read", request, target_type="tenant")
    start, end = _range(start, end, export=True)
    where = _event_filter(principal.tenant_id, project, action, outcome, actor, start, end)
    assert start is not None and end is not None
    return _export(
        request,
        principal,
        scope="tenant",
        project_id=None,
        kind="audit",
        start=start,
        end=end,
        pages=_event_pages(where),
    )
