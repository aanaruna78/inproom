"""What applies to a project (INPROOM-250, story INPROOM-39), and the tenant's defaults behind it.

The tenant's defaults are defaults, not a ceiling: a project can choose another policy or other regions. Until
a tenant admin sets them, `tenant_default` means cloud_allowed without a restriction of regions.
"""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Header, Request, Response
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import Connection, func, insert, select, update
from sqlalchemy.exc import IntegrityError

from app import audit
from app.api_errors import precondition_failed
from app.auth import CurrentPrincipal, Principal
from app.authz import require_tenant
from app.db import tenant_session
from app.db_schema import outbox_events, projects, tenant_model_defaults
from app.models.policy import Effective
from app.modules.settings import ProjectSettings, Regions, current_settings, parse_if_match

router = APIRouter(tags=["models"])
PROBLEM = {"description": "problem+json"}
PATH = "/v1/tenant/model-defaults"
PERMISSION = "tenant.model_policy.manage"


class ModelDefaults(BaseModel):
    policy: Literal["cloud_allowed", "local_only"]
    regions: list[str]  # empty: no restriction
    version: int  # 0: never set
    updated_by: str | None
    updated_at: datetime | None


class ModelDefaultsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    policy: Literal["cloud_allowed", "local_only"]
    regions: Regions = []

    @field_validator("regions")
    @classmethod
    def _canonical(cls, v: list[str]) -> list[str]:
        return sorted(set(v))


UNSET = ModelDefaults(policy="cloud_allowed", regions=[], version=0, updated_by=None, updated_at=None)


def defaults(conn: Connection, tenant_id: uuid.UUID) -> ModelDefaults:
    d = tenant_model_defaults
    row = conn.execute(select(d).where(d.c.tenant_id == tenant_id)).mappings().first()
    return ModelDefaults(**{k: row[k] for k in ModelDefaults.model_fields}) if row else UNSET


def combine(settings: ProjectSettings, default: ModelDefaults) -> Effective:
    policy = default.policy if settings.model_policy == "tenant_default" else settings.model_policy
    regions = default.regions if settings.model_regions is None else settings.model_regions
    return Effective(policy, tuple(regions))


def effective(conn: Connection, tenant_id: uuid.UUID, project: Any) -> Effective:
    settings = current_settings(conn, tenant_id, dict(project)).settings
    return combine(settings, defaults(conn, tenant_id))


def embed_what_is_allowed_now(
    conn: Connection, tenant_id: uuid.UUID, project_id: uuid.UUID, before: Effective, after: Effective
) -> None:
    """What a restriction kept from the embedder is embedded once it is lifted, without anyone asking."""
    from app.content.embed import queue_embed
    from app.content.embeddings import embedder_allowed

    if embedder_allowed(after) and not embedder_allowed(before):
        queue_embed(conn, tenant_id, project_id, "manual")


@router.get(
    PATH, response_model=ModelDefaults, summary="What `tenant_default` means for this tenant's projects"
)
def get_model_defaults(request: Request, response: Response, principal: CurrentPrincipal) -> ModelDefaults:
    require_tenant(principal, "tenant.read", request, target_type="tenant")
    with tenant_session(principal.tenant_id) as conn:
        found = defaults(conn, principal.tenant_id)
    response.headers["ETag"] = f'"{found.version}"'
    return found


@router.put(
    PATH,
    response_model=ModelDefaults,
    summary="Set the default model policy and regions (If-Match = version). Tenant admins only",
    responses={s: PROBLEM for s in (403, 412, 422, 428)},
)
def put_model_defaults(
    request: Request,
    response: Response,
    principal: CurrentPrincipal,
    payload: Annotated[ModelDefaultsUpdate, Body()],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> ModelDefaults:
    require_tenant(principal, PERMISSION, request, target_type="tenant", target_id=str(principal.tenant_id))
    expected = parse_if_match(if_match, "defaults")
    stale = precondition_failed("The defaults were changed meanwhile; read them again")
    d, tenant = tenant_model_defaults, principal.tenant_id
    with tenant_session(tenant) as conn:
        before = defaults(conn, tenant)
        if before.version != expected:
            raise stale
        if (before.policy, before.regions) != (payload.policy, payload.regions) or not before.version:
            values = {
                "policy": payload.policy,
                "regions": payload.regions,
                "version": expected + 1,
                "updated_by": principal.user_id,
            }
            try:
                if expected:
                    done = conn.execute(
                        update(d)
                        .where(d.c.tenant_id == tenant, d.c.version == expected)
                        .values(**values, updated_at=func.now())
                    )
                    if done.rowcount != 1:
                        raise stale
                else:
                    _ensure(conn, principal)
                    conn.execute(insert(d).values(tenant_id=tenant, **values))
            except IntegrityError:
                raise stale from None
            after = defaults(conn, tenant)
            for project in conn.execute(select(projects).where(projects.c.status != "ARCHIVED")).mappings():
                s = current_settings(conn, tenant, dict(project)).settings
                old, new = combine(s, before), combine(s, after)
                embed_what_is_allowed_now(conn, tenant, project["id"], old, new)
            event = {
                "from": before.model_dump(mode="json", include={"policy", "regions", "version"})
            } | values
            audit.record(
                conn,
                principal,
                "tenant.model_defaults.update",
                "tenant",
                str(tenant),
                trace_id=request.state.trace_id,
                payload=event,
                reason=f"policy {payload.policy}, regions {', '.join(payload.regions) or 'unrestricted'}",
            )
            stmt = insert(outbox_events)
            conn.execute(stmt.values(tenant_id=tenant, type="tenant.model_defaults.changed", payload=event))
        found = defaults(conn, tenant)
    response.headers["ETag"] = f'"{found.version}"'
    return found


def _ensure(conn: Connection, principal: Principal) -> None:
    from app.modules.workspaces import ensure_tenant

    ensure_tenant(conn, principal)
