"""Token budgets (INPROOM-256 / story INPROOM-40): a tenant's monthly ceiling, project budgets, and usage.

Before each attempt is sent, its most (the estimated input plus the maximum output) is reserved against the
project's budget and the tenant's ceiling for the calendar month (UTC), in the transaction that puts the
attempt on record. Settling moves what the attempt used from `reserved` to `used`. An attempt that was not
sent costs nothing; one whose usage is not fully reported costs its whole reservation; one that is never
settled (its process died) stays reserved, which counts like used. A limit is never passed: concurrent
attempts take the same rows in the same order (tenant, then project), and read the limits only once they
hold them; a change of a limit takes the same row first, so it waits for a reservation in progress, and every
reservation after it sees the new limit (INPROOM-261). A project budget change locks the project row FOR
NO KEY UPDATE, which lets an attempt's record (its foreign key to the project) through: no deadlock
(INPROOM-265).

Unset limits are unlimited. Limits are tokens; prices only give an estimate.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Body, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Connection, and_, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from app import audit
from app.api_errors import precondition_failed
from app.auth import CurrentPrincipal
from app.authz import authorize, require_tenant
from app.db import tenant_session
from app.db_schema import (
    model_budgets,
    model_calls,
    model_usage_project,
    model_usage_tenant,
    projects,
)
from app.models.contract import ModelError
from app.models.registry import get_models
from app.modules.settings import current_settings, parse_if_match

router = APIRouter(tags=["models"])
PROBLEM = {"description": "problem+json"}
PATH = "/v1/tenant/model-budget"
PERMISSION = "tenant.model_policy.manage"
MONTH = r"^20\d{2}-(0[1-9]|1[0-2])$"  # INPROOM-262: years Python's dates can always step through


class ModelBudgetExceeded(ModelError):
    code, status = "MODEL_BUDGET_EXCEEDED", 429


# ---------------------------------------------------------------- months


def month_of(at: datetime) -> date:
    return date(at.year, at.month, 1)


def next_month(m: date) -> date:
    return date(m.year + m.month // 12, m.month % 12 + 1, 1)


def seconds_left(now: datetime) -> int:
    end = datetime.combine(next_month(month_of(now)), datetime.min.time(), UTC)
    return max(1, int((end - now).total_seconds()))


def _month(value: str | None) -> date:
    if value is None:
        return month_of(datetime.now(UTC))
    year, mon = value.split("-")
    return date(int(year), int(mon), 1)


# ---------------------------------------------------------------- reserve and settle


@dataclass(frozen=True)
class Reservation:
    tokens: int
    month: date


def ceiling(conn: Connection, tenant_id: uuid.UUID) -> tuple[int | None, int]:
    """(monthly tokens or None for unlimited, version; 0 = never set)."""
    b = model_budgets
    row = conn.execute(select(b.c.monthly_tokens, b.c.version).where(b.c.tenant_id == tenant_id)).first()
    return (row[0], row[1]) if row else (None, 0)


def _locked(conn: Connection, table: Any, key: dict[str, Any]) -> Any:
    conn.execute(pg_insert(table).values(**key).on_conflict_do_nothing())
    where = and_(*(table.c[k] == v for k, v in key.items()))
    return conn.execute(select(table.c.used, table.c.reserved).where(where).with_for_update()).one()


def reserve(conn: Connection, tenant_id: uuid.UUID, project_id: uuid.UUID, tokens: int) -> Reservation:
    """Raises ModelBudgetExceeded, naming the limit, when `tokens` does not fit. Call inside the transaction
    that records the attempt, so the reservation and the record exist together or not at all."""
    now = datetime.now(UTC)
    month = month_of(now)
    tenant_row = _locked(conn, model_usage_tenant, {"tenant_id": tenant_id, "month": month})
    project_row = _locked(
        conn, model_usage_project, {"tenant_id": tenant_id, "project_id": project_id, "month": month}
    )
    # only now: a change of either limit holds one of these rows until it commits (INPROOM-261)
    limit, _ = ceiling(conn, tenant_id)
    project = conn.execute(select(projects).where(projects.c.id == project_id)).mappings().one()
    budget = current_settings(conn, tenant_id, dict(project)).settings.model_budget.monthly_tokens
    for name, cap, row in (
        ("tenant's monthly ceiling", limit, tenant_row),
        ("project's monthly budget", budget, project_row),
    ):
        if cap is not None and row.used + row.reserved + tokens > cap:
            left = max(0, cap - row.used - row.reserved)
            raise ModelBudgetExceeded(
                f"The {name} of {cap} tokens has {left} left; this call may need {tokens}",
                seconds_left(now),
            )
    for table, where in (
        (model_usage_tenant, model_usage_tenant.c.tenant_id == tenant_id),
        (model_usage_project, model_usage_project.c.project_id == project_id),
    ):
        conn.execute(
            update(table).where(where, table.c.month == month).values(reserved=table.c.reserved + tokens)
        )
    return Reservation(tokens, month)


def hold_month(conn: Connection, tenant_id: uuid.UUID, project_id: uuid.UUID | None = None) -> None:
    """Before changing a limit: wait for reservations in progress of this month, and keep new ones waiting
    until the change commits (the tenant's row for the ceiling, the project's row for its budget)."""
    month = month_of(datetime.now(UTC))
    if project_id is None:
        _locked(conn, model_usage_tenant, {"tenant_id": tenant_id, "month": month})
    else:
        _locked(conn, model_usage_project, {"tenant_id": tenant_id, "project_id": project_id, "month": month})


def charge(reserved: int, sent: bool, input_tokens: int | None, output_tokens: int | None) -> int:
    """What an attempt counts against the budgets."""
    if not sent:
        return 0
    if input_tokens is None or output_tokens is None:
        return reserved  # not fully reported: it may have used all of it
    return input_tokens + output_tokens


def settle(
    conn: Connection,
    tenant_id: uuid.UUID,
    project_id: uuid.UUID,
    month: date,
    reserved: int,
    charged: int,
) -> None:
    for table, where in (
        (model_usage_tenant, model_usage_tenant.c.tenant_id == tenant_id),
        (model_usage_project, model_usage_project.c.project_id == project_id),
    ):
        conn.execute(
            update(table)
            .where(where, table.c.month == month)
            .values(reserved=table.c.reserved - reserved, used=table.c.used + charged)
        )


# ---------------------------------------------------------------- the tenant ceiling


class ModelBudget(BaseModel):
    monthly_tokens: int | None  # null: unlimited
    version: int  # 0: never set
    updated_by: str | None
    updated_at: datetime | None


class ModelBudgetUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    monthly_tokens: int | None = Field(ge=1, le=10**15, description="null: unlimited")


def _budget(conn: Connection, tenant_id: uuid.UUID) -> ModelBudget:
    b = model_budgets
    row = conn.execute(select(b).where(b.c.tenant_id == tenant_id)).mappings().first()
    if row is None:
        return ModelBudget(monthly_tokens=None, version=0, updated_by=None, updated_at=None)
    return ModelBudget(**{k: row[k] for k in ModelBudget.model_fields})


@router.get(PATH, response_model=ModelBudget, summary="The tenant's monthly token ceiling for model calls")
def get_model_budget(request: Request, response: Response, principal: CurrentPrincipal) -> ModelBudget:
    require_tenant(principal, "tenant.read", request, target_type="tenant")
    with tenant_session(principal.tenant_id) as conn:
        found = _budget(conn, principal.tenant_id)
    response.headers["ETag"] = f'"{found.version}"'
    return found


@router.put(
    PATH,
    response_model=ModelBudget,
    summary="Set the tenant's monthly token ceiling (If-Match = version). Tenant admins only",
    responses={s: PROBLEM for s in (403, 412, 422, 428)},
)
def put_model_budget(
    request: Request,
    response: Response,
    principal: CurrentPrincipal,
    payload: Annotated[ModelBudgetUpdate, Body()],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> ModelBudget:
    require_tenant(principal, PERMISSION, request, target_type="tenant", target_id=str(principal.tenant_id))
    expected = parse_if_match(if_match, "budget")
    stale = precondition_failed("The ceiling was changed meanwhile; read it again")
    b, tenant = model_budgets, principal.tenant_id
    with tenant_session(tenant) as conn:
        from app.modules.workspaces import ensure_tenant

        ensure_tenant(conn, principal)  # the usage row refers to the tenant
        hold_month(conn, tenant)
        before = _budget(conn, tenant)
        if before.version != expected:
            raise stale
        if before.monthly_tokens != payload.monthly_tokens or not before.version:
            values = {
                "monthly_tokens": payload.monthly_tokens,
                "version": expected + 1,
                "updated_by": principal.user_id,
            }
            try:
                if expected:
                    done = conn.execute(
                        update(b)
                        .where(b.c.tenant_id == tenant, b.c.version == expected)
                        .values(**values, updated_at=func.now())
                    )
                    if done.rowcount != 1:
                        raise stale
                else:
                    conn.execute(insert(b).values(tenant_id=tenant, **values))
            except IntegrityError:
                raise stale from None
            audit.record(
                conn,
                principal,
                "tenant.model_budget.update",
                "tenant",
                str(tenant),
                trace_id=request.state.trace_id,
                payload={"from": before.monthly_tokens} | values,
                reason=f"monthly ceiling {payload.monthly_tokens or 'unlimited'}",
            )
        found = _budget(conn, tenant)
    response.headers["ETag"] = f'"{found.version}"'
    return found


# ---------------------------------------------------------------- usage


class UsageLine(BaseModel):
    task: str
    model: str
    attempts: int
    input_tokens: int  # as reported
    output_tokens: int
    charged_tokens: int  # counted against the budgets
    unreported: int  # attempts sent without full usage: charged their reservation, not priced
    estimated_cost: float | None  # from the model's configured prices today; null: no price
    currency: str | None


class Counters(BaseModel):
    used: int
    reserved: int  # attempts not settled: running now, or their process died (counted like used)
    limit: int | None  # null: unlimited


class ProjectUsage(BaseModel):
    month: str
    project: Counters
    tenant: Counters
    lines: list[UsageLine]


class TenantProjectUsage(Counters):
    project_id: uuid.UUID
    name: str
    lines: list[UsageLine]  # by task and model, with estimated costs (INPROOM-263)


class TenantUsage(BaseModel):
    month: str
    tenant: Counters
    projects: list[TenantProjectUsage]


def _counters(conn: Connection, table: Any, where: Any, month: date) -> tuple[int, int]:
    row = conn.execute(select(table.c.used, table.c.reserved).where(where, table.c.month == month)).first()
    return (row[0], row[1]) if row else (0, 0)


def _lines(conn: Connection, project_id: uuid.UUID, month: date) -> list[UsageLine]:
    m = model_calls
    start = datetime.combine(month, datetime.min.time(), UTC)
    end = datetime.combine(next_month(month), datetime.min.time(), UTC)
    unreported = (m.c.input_tokens.is_(None) | m.c.output_tokens.is_(None)) & (m.c.charged_tokens > 0)
    stmt = (
        select(
            m.c.task,
            m.c.model_name,
            func.count(),
            func.coalesce(func.sum(m.c.input_tokens), 0),
            func.coalesce(func.sum(m.c.output_tokens), 0),
            func.coalesce(func.sum(m.c.charged_tokens), 0),
            func.count().filter(unreported),
        )
        .where(m.c.project_id == project_id, m.c.created_at >= start, m.c.created_at < end)
        .group_by(m.c.task, m.c.model_name)
        .order_by(m.c.task, m.c.model_name)
    )
    try:
        prices = {a.ref.name: a.ref.price for a in get_models()}
    except ModelError:
        prices = {}
    out = []
    for task, model, n, inp, outp, charged, missing in conn.execute(stmt):
        price = prices.get(model)
        cost = round((inp * price[0] + outp * price[1]) / 1_000_000, 6) if price else None
        out.append(
            UsageLine(
                task=task,
                model=model,
                attempts=n,
                input_tokens=inp,
                output_tokens=outp,
                charged_tokens=charged,
                unreported=missing,
                estimated_cost=cost,
                currency=price[2] if price else None,
            )
        )
    return out


@router.get(
    "/v1/projects/{project_id}/models/usage",
    response_model=ProjectUsage,
    summary="The project's model token usage in a month (UTC), against its budget and the tenant's ceiling",
    responses={404: PROBLEM, 422: PROBLEM},
)
def project_usage(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    month: Annotated[str | None, Query(pattern=MONTH, description="YYYY-MM; default: this month")] = None,
) -> ProjectUsage:
    when = _month(month)
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, "project.read", project_id)
        budget = current_settings(conn, principal.tenant_id, access.project).settings.model_budget
        limit, _ = ceiling(conn, principal.tenant_id)
        p = _counters(conn, model_usage_project, model_usage_project.c.project_id == project_id, when)
        t = _counters(conn, model_usage_tenant, model_usage_tenant.c.tenant_id == principal.tenant_id, when)
        lines = _lines(conn, project_id, when)
    return ProjectUsage(
        month=when.strftime("%Y-%m"),
        project=Counters(used=p[0], reserved=p[1], limit=budget.monthly_tokens),
        tenant=Counters(used=t[0], reserved=t[1], limit=limit),
        lines=lines,
    )


@router.get(
    "/v1/tenant/model-usage",
    response_model=TenantUsage,
    summary="The tenant's model token usage in a month (UTC), per project. Tenant admins and auditors",
    responses={403: PROBLEM, 422: PROBLEM},
)
def tenant_usage(
    request: Request,
    principal: CurrentPrincipal,
    month: Annotated[str | None, Query(pattern=MONTH, description="YYYY-MM; default: this month")] = None,
) -> TenantUsage:
    require_tenant(principal, "audit.read", request, target_type="tenant")
    when = _month(month)
    u = model_usage_project
    with tenant_session(principal.tenant_id) as conn:
        limit, _ = ceiling(conn, principal.tenant_id)
        t = _counters(conn, model_usage_tenant, model_usage_tenant.c.tenant_id == principal.tenant_id, when)
        stmt = (
            select(projects, u.c.used, u.c.reserved)
            .join(u, and_(u.c.project_id == projects.c.id, u.c.month == when))
            .order_by(projects.c.name)
        )
        rows = []
        for r in conn.execute(stmt).mappings():
            budget = current_settings(conn, principal.tenant_id, dict(r)).settings.model_budget.monthly_tokens
            rows.append(
                TenantProjectUsage(
                    project_id=r["id"],
                    name=r["name"],
                    used=r["used"],
                    reserved=r["reserved"],
                    limit=budget,
                    lines=_lines(conn, r["id"], when),
                )
            )
    return TenantUsage(
        month=when.strftime("%Y-%m"), tenant=Counters(used=t[0], reserved=t[1], limit=limit), projects=rows
    )
