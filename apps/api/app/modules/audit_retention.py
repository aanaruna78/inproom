"""How long a tenant keeps evidence and audit events, and the daily purge (INPROOM-301 / story INPROOM-45).

- `GET /v1/tenant/audit-retention` (audit.read: tenant admins and auditors) and `PUT` (tenant admins only):
  1 to 10 years, 7 until set. A change is audited as `audit.retention_changed`.
- The worker's schedule tick queues one `audit_purge` job per tenant a day (`AUTO_SCHEDULE`). The job computes
  the cutoff (now minus the tenant's years, 29 February falling back to the 28th) and calls the database's
  `purge_audit_evidence`, the only path that deletes evidence: it spares chains whose write is still open and
  refuses a cutoff less than a year ago. Each purge is audited as `audit.purged`, with its counts.
"""

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Body, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import Connection, func, select, text
from sqlalchemy.dialects.postgresql import insert

from app import audit
from app.api_errors import ApiError
from app.auth import CurrentPrincipal
from app.authz import require_tenant
from app.db import tenant_session
from app.db_schema import tenant_audit_settings
from app.modules.workspaces import ensure_tenant
from app.sync import queue
from app.sync.worker import JobContext, handler

router = APIRouter(tags=["audit"])
PROBLEM = {"description": "problem+json"}
PATH = "/v1/tenant/audit-retention"
PERMISSION = "tenant.audit_retention.manage"
DEFAULT_YEARS = 7
MIN_YEARS, MAX_YEARS = 1, 10
AUTO_SCHEDULE = True  # tests switch it off, except the suite about the purge itself


class AuditRetention(BaseModel):
    retention_years: int
    default: bool  # true: never set, the default applies
    updated_by: str | None
    updated_at: datetime | None


class AuditRetentionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    retention_years: int = Field(ge=MIN_YEARS, le=MAX_YEARS, strict=True)


def retention_years(conn: Connection, tenant_id: uuid.UUID) -> AuditRetention:
    s = tenant_audit_settings
    row = conn.execute(select(s).where(s.c.tenant_id == tenant_id)).mappings().first()
    if row is None:
        return AuditRetention(retention_years=DEFAULT_YEARS, default=True, updated_by=None, updated_at=None)
    return AuditRetention(
        retention_years=row["retention_years"],
        default=False,
        updated_by=row["updated_by"],
        updated_at=row["updated_at"],
    )


def _invalid(detail: str) -> ApiError:
    return ApiError(422, "RETENTION_INVALID", "Invalid retention", detail)


@router.get(
    PATH, response_model=AuditRetention, summary="How long this tenant keeps evidence and audit events"
)
def get_retention(request: Request, principal: CurrentPrincipal) -> AuditRetention:
    require_tenant(principal, "audit.read", request, target_type="tenant", target_id=str(principal.tenant_id))
    with tenant_session(principal.tenant_id) as conn:
        return retention_years(conn, principal.tenant_id)


@router.put(
    PATH,
    response_model=AuditRetention,
    summary="Set how long this tenant keeps evidence and audit events (1 to 10 years). Tenant admins only",
    responses={s: PROBLEM for s in (403, 422)},
    openapi_extra={  # the body is validated by hand, for RETENTION_INVALID; this documents its shape
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": AuditRetentionUpdate.model_json_schema()}},
        }
    },
)
def put_retention(
    request: Request, principal: CurrentPrincipal, payload: Annotated[dict[str, Any], Body()]
) -> AuditRetention:
    tenant = principal.tenant_id
    require_tenant(principal, PERMISSION, request, target_type="tenant", target_id=str(tenant))
    try:
        years = AuditRetentionUpdate.model_validate(payload).retention_years
    except ValidationError:
        raise _invalid(
            f"`retention_years` must be a whole number of years from {MIN_YEARS} to {MAX_YEARS}, "
            "and nothing else"
        ) from None
    s = tenant_audit_settings
    with tenant_session(tenant) as conn:
        before = retention_years(conn, tenant)
        if before.default or before.retention_years != years:
            values = {"retention_years": years, "updated_by": principal.user_id}
            ensure_tenant(conn, principal)  # a tenant's first write may come before any workspace
            conn.execute(
                insert(s)
                .values(tenant_id=tenant, **values)
                .on_conflict_do_update(
                    index_elements=[s.c.tenant_id], set_=values | {"updated_at": func.now()}
                )
            )
            audit.record(
                conn,
                principal,
                "audit.retention_changed",
                "tenant",
                str(tenant),
                trace_id=request.state.trace_id,
                payload={"from": before.retention_years, "from_default": before.default, "to": years},
                reason=f"retention {before.retention_years} -> {years} years",
            )
        return retention_years(conn, tenant)


def cutoff(now: datetime, years: int) -> datetime:
    """`now` minus `years` calendar years; 29 February becomes the 28th in a year without it."""
    try:
        return now.replace(year=now.year - years)
    except ValueError:
        return now.replace(year=now.year - years, day=28)


def purge_tenant(conn: Connection, tenant_id: uuid.UUID, now: datetime) -> dict[str, Any]:
    years = retention_years(conn, tenant_id).retention_years
    before = cutoff(now, years)
    row = conn.execute(
        text("SELECT chains, records, events FROM purge_audit_evidence(:t, :c)"),
        {"t": tenant_id, "c": before},
    ).one()
    return {
        "retention_years": years,
        "cutoff": before.isoformat(),
        "chains": row.chains,
        "records": row.records,
        "events": row.events,
    }


@handler("audit_purge")
def audit_purge(ctx: JobContext) -> dict[str, Any]:
    with tenant_session(ctx.tenant) as conn:  # purge, audit and finish the job in one transaction
        result = purge_tenant(conn, ctx.tenant, datetime.now(UTC))
        audit.record(
            conn,
            queue.system_principal(ctx.tenant),
            "audit.purged",
            "tenant",
            str(ctx.tenant),
            trace_id=ctx.trace_id,
            payload=result,
            reason=(
                f"retention {result['retention_years']} years: {result['chains']} evidence chains "
                f"({result['records']} records) and {result['events']} audit events before {result['cutoff']}"
            ),
        )
        queue.succeed(conn, ctx.job, result)
    return result
