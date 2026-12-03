"""Customer model keys and project grants (INPROOM-240 / story INPROOM-38).

A tenant admin stores the organization's own provider key, and grants it to projects for named models. A
key is write-only: no response, log, audit event or stored response holds it or a part of it. It belongs to
one provider origin, bound into its encryption. The provider is asked about a key before it is stored; that
call and the KMS's run outside any database transaction.

Revoking destroys the key but keeps its grants, so calls fail instead of moving to the deployment's key. Only
removing a project's last grant, explicitly, returns the project to the deployment's key.
"""

import logging
import re
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Body, Header, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from sqlalchemy import Connection, delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError

from app import audit
from app.api_errors import ApiError, conflict, precondition_failed, unprocessable
from app.auth import CurrentPrincipal, Principal
from app.authz import deny_not_found, require_tenant
from app.config import get_settings
from app.connectors import kms
from app.connectors.egress import EgressDenied, validate_base_url
from app.connectors.keyring import Secret, keyed_hash
from app.db import tenant_session
from app.db_schema import model_key_grants, model_keys, outbox_events, projects
from app.idempotency import complete, replay_or_claim, request_fingerprint, validate_key
from app.models import registry
from app.models.adapters import auth_headers
from app.models.contract import ModelError, ModelNotConfigured
from app.models.transport import Transport
from app.modules.settings import parse_if_match
from app.modules.workspaces import ensure_tenant, is_unique_violation

router = APIRouter(tags=["model keys"])
log = logging.getLogger(__name__)
PROBLEM = {"description": "problem+json"}
PERMISSION = "tenant.model_key.manage"
BASE = "/v1/model-keys"
VERIFY_SECONDS = 10.0
_KEY = re.compile(r"[\x21-\x7e]{8,400}")


class _Secret(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: SecretStr = Field(description="The provider's API key; write-only, never returned")

    @field_validator("key")
    @classmethod
    def _usable(cls, v: SecretStr) -> SecretStr:
        if not _KEY.fullmatch(v.get_secret_value()):
            raise ValueError("must be 8 to 400 printable ASCII characters without spaces")
        return v


class ModelKeyCreate(_Secret):
    name: str = Field(min_length=1, max_length=80)
    adapter: Literal["openai-compatible", "anthropic"]
    base_url: str = Field(max_length=300, description="For example https://api.anthropic.com/v1")


class ModelKeyRotate(_Secret):
    pass


class GrantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    models: list[Annotated[str, Field(max_length=60)]] = Field(
        min_length=1,
        max_length=20,
        description="Exactly the models this project may use with this key, the embedding model included",
    )
    replace: bool = Field(
        default=False,
        description="Also take over models the project uses with another ACTIVE key. A revoked key's grants "
        "are always taken over, in one step, so the project never falls back to the deployment's key",
    )


class Grant(BaseModel):
    project_id: uuid.UUID
    models: list[str]


class ModelKey(BaseModel):
    id: uuid.UUID
    name: str
    adapter: str
    base_url: str
    origin: str = Field(description="The only place this key is ever sent")
    version: int = Field(description="Of the secret; the If-Match value for a rotation")
    status: Literal["ACTIVE", "REVOKED"]
    verified: bool = Field(description="False: the provider did not allow checking the key")
    key_hash: str = Field(description="Identifies the key to compare two entries; holds no part of it")
    grants: list[Grant]
    last_used_at: datetime | None
    last_rejected_at: datetime | None
    created_by: str
    created_at: datetime
    updated_at: datetime


class GrantResult(BaseModel):
    key_id: uuid.UUID
    project_id: uuid.UUID
    models: list[str]
    taken_over: list[str] = Field(description="Models the project used with another key until now")


# ---------------------------------------------------------------- helpers


def aad(tenant_id: uuid.UUID, key_id: uuid.UUID, version: int, origin: str) -> bytes:
    return f"inproom:model-key:{tenant_id}:{key_id}:{version}:{origin}".encode()


def origin_of(base_url: str) -> str:
    parts = urlsplit(base_url)
    return f"{parts.scheme}://{parts.netloc}"


def _allowed_base(url: str) -> str:
    s = get_settings()
    for hosts in (s.model_allowed_hosts, s.model_local_allowed_hosts):
        try:
            return validate_base_url(url, hosts, "model")
        except EgressDenied:
            continue
    raise unprocessable(
        "MODEL_KEY_ORIGIN_NOT_ALLOWED", "base_url is not on this deployment's model egress allowlists"
    )


def _hash(principal: Principal, secret: Secret) -> str:
    return keyed_hash(secret, f"model-key:{principal.tenant_id}")


def _verify(adapter: str, base_url: str, secret: Secret) -> bool:
    """Ask the provider for its model list, which costs nothing. Raises unless the key may be stored; False
    when the provider does not say (a restricted key, or a server without a model list)."""
    try:
        reply = Transport(base_url, auth_headers(adapter, secret.reveal())).get("/models", VERIFY_SECONDS)
    except ModelError:
        reply = None
    if reply and reply.status == 401:
        raise unprocessable("MODEL_KEY_REJECTED", "The provider rejected this key. Nothing was stored")
    if reply and reply.status in (200, 403, 404, 405):
        return reply.status == 200
    raise ApiError(
        503,
        "MODEL_KEY_UNVERIFIABLE",
        "Key not verified",
        "The provider could not be asked about this key. Nothing was stored; retry shortly",
        headers={"Retry-After": "30"},
        retryable=True,
    )


def _seal(
    principal: Principal, key_id: uuid.UUID, version: int, origin: str, secret: Secret
) -> dict[str, Any]:
    sealed = kms.seal(secret, aad(principal.tenant_id, key_id, version, origin))
    return {k: getattr(sealed, k) for k in ("kms_provider", "key_id", "wrapped_key", "nonce", "ciphertext")}


def _sealed(row: Any) -> kms.Sealed:
    return kms.Sealed(
        row["kms_provider"], row["key_id"], row["wrapped_key"], bytes(row["nonce"]), bytes(row["ciphertext"])
    )


def renew(session: Any, tenant_id: uuid.UUID, key_id: uuid.UUID) -> str:
    """For `make rewrap-secrets`, like app.connectors.vault.renew. A rotation or revocation meanwhile wins."""
    m = model_keys.c
    with session() as conn:
        row = conn.execute(select(model_keys).where(m.id == key_id)).mappings().first()
    if row is None or row["status"] == "REVOKED":
        return "current"
    old = _sealed(row)
    new = kms.renew(old, aad(tenant_id, key_id, row["version"], row["origin"]))
    if new is old:
        return "current"
    same = (m.id == key_id, m.ciphertext == row["ciphertext"], m.wrapped_key == row["wrapped_key"])
    with session() as conn:
        done = conn.execute(update(model_keys).where(*same).values(**vars(new)))
    return "moved" if done.rowcount else "changed"


NO_SECRET = dict.fromkeys(("kms_provider", "key_id", "wrapped_key", "nonce", "ciphertext"))


def _load(
    conn: Connection, principal: Principal, request: Request, key_id: uuid.UUID, lock: bool = False
) -> dict[str, Any]:
    stmt = select(model_keys).where(model_keys.c.tenant_id == principal.tenant_id, model_keys.c.id == key_id)
    row = conn.execute(stmt.with_for_update() if lock else stmt).mappings().first()
    if row is None:
        raise deny_not_found(
            principal,
            request,
            action=PERMISSION,
            resource="Model key",
            target_type="model_key",
            target_id=str(key_id),
        )
    return dict(row)


def _project(
    conn: Connection, principal: Principal, request: Request, project_id: uuid.UUID
) -> dict[str, Any]:
    """Locked, so that two grants for one project are decided one after the other."""
    row = (
        conn.execute(
            select(projects)
            .where(projects.c.tenant_id == principal.tenant_id, projects.c.id == project_id)
            .with_for_update()
        )
        .mappings()
        .first()
    )
    if row is None:
        raise deny_not_found(
            principal,
            request,
            action=PERMISSION,
            resource="Project",
            target_type="project",
            target_id=str(project_id),
        )
    return dict(row)


def _out(conn: Connection, rows: list[dict[str, Any]]) -> list[ModelKey]:
    g = model_key_grants.c
    found = conn.execute(
        select(g.key_id, g.project_id, g.model_name)
        .where(g.key_id.in_([r["id"] for r in rows]))
        .order_by(g.project_id, g.model_name)
    ).all()
    grants: dict[uuid.UUID, dict[uuid.UUID, list[str]]] = {}
    for key_id, project_id, model in found:
        grants.setdefault(key_id, {}).setdefault(project_id, []).append(model)
    return [
        ModelKey(
            **{k: r[k] for k in ModelKey.model_fields if k not in ("grants", "key_hash")},
            key_hash=r["key_hash"][:12],
            grants=[Grant(project_id=p, models=m) for p, m in grants.get(r["id"], {}).items()],
        )
        for r in rows
    ]


def _event(
    conn: Connection,
    principal: Principal,
    request: Request,
    action: str,
    row: dict[str, Any],
    project_id: uuid.UUID | None = None,
    reason: str | None = None,
    **extra: Any,
) -> None:
    payload = {"key_id": str(row["id"]), "name": row["name"], "version": row["version"]} | extra
    if project_id:
        payload["project_id"] = str(project_id)
    audit.record(
        conn,
        principal,
        action,
        "model_key",
        str(row["id"]),
        trace_id=request.state.trace_id,
        payload=payload,
        project_id=project_id,
        reason=reason,
    )
    conn.execute(insert(outbox_events).values(tenant_id=principal.tenant_id, type=action, payload=payload))


def _not_revoked(row: dict[str, Any]) -> None:
    if row["status"] == "REVOKED":
        raise conflict("MODEL_KEY_REVOKED", "This key was revoked; create a new key")


# ---------------------------------------------------------------- routes


@router.post(
    BASE,
    status_code=201,
    response_model=ModelKey,
    summary="Store a customer model key (verified with the provider first). Requires Idempotency-Key",
    responses={s: PROBLEM for s in (400, 403, 409, 422, 503)},
)
def create_model_key(
    request: Request,
    principal: CurrentPrincipal,
    payload: Annotated[ModelKeyCreate, Body()],
    idempotency_key: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    require_tenant(principal, PERMISSION, request, target_type="model_key")
    if not idempotency_key:
        raise ApiError(400, "IDEMPOTENCY_KEY_REQUIRED", "Idempotency-Key required", "Send an Idempotency-Key")
    validate_key(idempotency_key)
    base_url, secret = _allowed_base(payload.base_url), Secret(payload.key.get_secret_value())
    key_hash = _hash(principal, secret)
    fingerprint = request_fingerprint(
        "POST",
        BASE,
        [principal.user_id, payload.name, payload.adapter, base_url, key_hash],
    )
    stored = replay_or_claim(principal.tenant_id, idempotency_key, fingerprint)
    if stored is not None:
        return stored
    with complete(principal.tenant_id, idempotency_key) as store:
        verified = _verify(payload.adapter, base_url, secret)
        key_id, origin = uuid.uuid4(), origin_of(base_url)
        sealed = _seal(principal, key_id, 1, origin, secret)
        try:
            with tenant_session(principal.tenant_id) as conn:
                ensure_tenant(conn, principal)
                row = dict(
                    conn.execute(
                        insert(model_keys)
                        .values(
                            id=key_id,
                            tenant_id=principal.tenant_id,
                            name=payload.name,
                            adapter=payload.adapter,
                            base_url=base_url,
                            origin=origin,
                            status="ACTIVE",
                            verified=verified,
                            key_hash=key_hash,
                            created_by=principal.user_id,
                            **sealed,
                        )
                        .returning(*model_keys.c)
                    )
                    .mappings()
                    .one()
                )
                _event(conn, principal, request, "model_key.created", row, origin=origin, verified=verified)
                body = _out(conn, [row])[0].model_dump(mode="json")
                store(conn, 201, body)
        except IntegrityError as exc:
            if is_unique_violation(exc, "uq_model_keys_name"):
                raise conflict("MODEL_KEY_NAME_EXISTS", "A model key with this name exists") from None
            raise
    return JSONResponse(body, status_code=201)


@router.get(
    BASE, response_model=list[ModelKey], summary="The tenant's model keys (never the keys themselves)"
)
def list_model_keys(request: Request, principal: CurrentPrincipal) -> list[ModelKey]:
    require_tenant(principal, PERMISSION, request, target_type="model_key")
    with tenant_session(principal.tenant_id) as conn:
        rows = conn.execute(
            select(model_keys)
            .where(model_keys.c.tenant_id == principal.tenant_id)
            .order_by(model_keys.c.created_at, model_keys.c.id)
        ).mappings()
        return _out(conn, [dict(r) for r in rows])


@router.get(BASE + "/{key_id}", response_model=ModelKey, summary="One model key", responses={404: PROBLEM})
def get_model_key(
    request: Request, response: Response, principal: CurrentPrincipal, key_id: uuid.UUID
) -> ModelKey:
    require_tenant(principal, PERMISSION, request, target_type="model_key", target_id=str(key_id))
    with tenant_session(principal.tenant_id) as conn:
        row = _load(conn, principal, request, key_id)
        response.headers["ETag"] = f'"{row["version"]}"'
        return _out(conn, [row])[0]


@router.put(
    BASE + "/{key_id}/secret",
    response_model=ModelKey,
    summary="Rotate (If-Match = version). Verified first; the old key stays until the new one is stored",
    responses={s: PROBLEM for s in (403, 404, 409, 412, 422, 428, 503)},
)
def rotate_model_key(
    request: Request,
    response: Response,
    principal: CurrentPrincipal,
    key_id: uuid.UUID,
    payload: Annotated[ModelKeyRotate, Body()],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> ModelKey:
    require_tenant(principal, PERMISSION, request, target_type="model_key", target_id=str(key_id))
    with tenant_session(principal.tenant_id) as conn:
        row = _load(conn, principal, request, key_id)
    expected = parse_if_match(if_match, "key")
    _not_revoked(row)
    if row["version"] != expected:
        raise precondition_failed("The key was rotated meanwhile; read it again")
    secret = Secret(payload.key.get_secret_value())
    if _allowed_base(row["base_url"]) != row["base_url"]:
        raise unprocessable("MODEL_KEY_ORIGIN_NOT_ALLOWED", "The key's base URL is no longer allowed")
    verified = _verify(row["adapter"], row["base_url"], secret)
    sealed = _seal(principal, key_id, expected + 1, row["origin"], secret)
    with tenant_session(principal.tenant_id) as conn:
        current = _load(conn, principal, request, key_id, lock=True)
        _not_revoked(current)
        if current["version"] != expected:
            raise precondition_failed("The key was rotated meanwhile; read it again")
        updated = dict(
            conn.execute(
                update(model_keys)
                .where(model_keys.c.id == key_id)
                .values(
                    version=expected + 1,
                    verified=verified,
                    key_hash=_hash(principal, secret),
                    last_rejected_at=None,
                    updated_at=func.now(),
                    **sealed,
                )
                .returning(*model_keys.c)
            )
            .mappings()
            .one()
        )
        _event(conn, principal, request, "model_key.rotated", updated, verified=verified)
        response.headers["ETag"] = f'"{updated["version"]}"'
        out = _out(conn, [updated])[0]
    # A new key may resume indexing that a rejected one paused (INPROOM-267). In its own transaction: queueing
    # checks the project row, which a grant locks before the key; this transaction holds the key.
    with tenant_session(principal.tenant_id) as conn:
        g = model_key_grants.c
        for project_id in conn.execute(select(g.project_id).distinct().where(g.key_id == key_id)).scalars():
            _queue_embed(conn, principal.tenant_id, project_id)
    return out


@router.post(
    BASE + "/{key_id}/revoke",
    response_model=ModelKey,
    summary="Destroy the stored key. Its grants stay, so calls fail rather than use the deployment's key",
    responses={s: PROBLEM for s in (403, 404)},
)
def revoke_model_key(request: Request, principal: CurrentPrincipal, key_id: uuid.UUID) -> ModelKey:
    require_tenant(principal, PERMISSION, request, target_type="model_key", target_id=str(key_id))
    with tenant_session(principal.tenant_id) as conn:
        row = _load(conn, principal, request, key_id, lock=True)
        if row["status"] != "REVOKED":
            row = dict(
                conn.execute(
                    update(model_keys)
                    .where(model_keys.c.id == key_id)
                    .values(status="REVOKED", updated_at=func.now(), **NO_SECRET)
                    .returning(*model_keys.c)
                )
                .mappings()
                .one()
            )
            _event(conn, principal, request, "model_key.revoked", row)
        return _out(conn, [row])[0]


@router.put(
    BASE + "/{key_id}/grants/{project_id}",
    response_model=GrantResult,
    summary="Set exactly which models a project may use with this key",
    responses={s: PROBLEM for s in (403, 404, 409, 422, 503)},
)
def put_grant(
    request: Request,
    principal: CurrentPrincipal,
    key_id: uuid.UUID,
    project_id: uuid.UUID,
    payload: Annotated[GrantRequest, Body()],
) -> GrantResult:
    require_tenant(principal, PERMISSION, request, target_type="model_key", target_id=str(key_id))
    g, wanted = model_key_grants.c, sorted(set(payload.models))
    with tenant_session(principal.tenant_id) as conn:
        _load(conn, principal, request, key_id)
        project = _project(conn, principal, request, project_id)  # always locked before a key
        key = _load(conn, principal, request, key_id, lock=True)
        if project["status"] == "ARCHIVED":
            raise conflict("PROJECT_ARCHIVED", "Archived projects are read-only; restore the project first")
        _not_revoked(key)
        _check_models(key, wanted)
        before = conn.execute(
            select(g.model_name, g.key_id, model_keys.c.status)
            .join(model_keys, model_keys.c.id == g.key_id)
            .where(g.project_id == project_id)
        ).all()
        own = sorted(r.model_name for r in before if r.key_id == key_id)
        others = [r for r in before if r.key_id != key_id and r.model_name in wanted]
        if not payload.replace and (held := sorted(r.model_name for r in others if r.status == "ACTIVE")):
            raise conflict(
                "MODEL_KEY_GRANT_EXISTS",
                f"The project uses another active key for: {', '.join(held)}. Send replace=true to take over",
            )
        taken = sorted(r.model_name for r in others)
        if own != wanted or taken:
            gone = sorted({*own, *taken})
            conn.execute(delete(model_key_grants).where(g.project_id == project_id, g.model_name.in_(gone)))
            conn.execute(
                insert(model_key_grants),
                [
                    {
                        "tenant_id": principal.tenant_id,
                        "project_id": project_id,
                        "model_name": model,
                        "key_id": key_id,
                        "granted_by": principal.user_id,
                    }
                    for model in wanted
                ],
            )
            _queue_embed(conn, principal.tenant_id, project_id)  # the project is locked already
            _event(
                conn,
                principal,
                request,
                "model_key.granted",
                key,
                project_id,
                models=wanted,
                before=own,
                taken_over=taken,
            )
    return GrantResult(key_id=key_id, project_id=project_id, models=wanted, taken_over=taken)


def _queue_embed(conn: Connection, tenant_id: uuid.UUID, project_id: uuid.UUID) -> None:
    """A grant change can let the project reach the embedder again (INPROOM-267). Coalesced with a queued run;
    a run with nothing to do ends at once."""
    from app.content.embed import queue_embed  # noqa: PLC0415 (import cycle)

    queue_embed(conn, tenant_id, project_id, "manual")


def _check_models(key: dict[str, Any], wanted: list[str]) -> None:
    s = get_settings()
    try:
        configured = {c.name: (c.adapter, origin_of(base)) for c, base in registry.parse(s.models)}
    except ModelNotConfigured as exc:  # names the field or the clash, never a value (INPROOM-271)
        raise ApiError(503, "MODEL_NOT_CONFIGURED", "Models not configured", exc.detail) from None
    if s.embedding_provider == "openai-compatible" and s.embedding_base_url:  # the embedder (INPROOM-266)
        configured.setdefault(s.embedding_model, ("openai-compatible", origin_of(s.embedding_base_url)))
    if unknown := [m for m in wanted if m not in configured]:
        raise unprocessable("MODEL_UNKNOWN", f"No such model in this deployment: {', '.join(unknown)}")
    if wrong := [m for m in wanted if configured[m] != (key["adapter"], key["origin"])]:
        raise unprocessable(
            "MODEL_KEY_ORIGIN_MISMATCH",
            f"This key belongs to another provider address or adapter than: {', '.join(wrong)}",
        )


@router.delete(
    BASE + "/{key_id}/grants/{project_id}",
    status_code=204,
    summary="Remove a project's grants of this key. With no grant left, the deployment's key is used again",
    responses={s: PROBLEM for s in (403, 404)},
)
def delete_grant(
    request: Request, principal: CurrentPrincipal, key_id: uuid.UUID, project_id: uuid.UUID
) -> Response:
    require_tenant(principal, PERMISSION, request, target_type="model_key", target_id=str(key_id))
    g = model_key_grants.c
    with tenant_session(principal.tenant_id) as conn:
        key = _load(conn, principal, request, key_id)
        _project(conn, principal, request, project_id)
        removed = sorted(
            conn.execute(
                delete(model_key_grants)
                .where(g.project_id == project_id, g.key_id == key_id)
                .returning(g.model_name)
            ).scalars()
        )
        if removed:
            _queue_embed(conn, principal.tenant_id, project_id)
            left = conn.execute(
                select(func.count()).select_from(model_key_grants).where(g.project_id == project_id)
            ).scalar_one()
            _event(
                conn,
                principal,
                request,
                "model_key.grant_removed",
                key,
                project_id,
                reason="the project returns to the deployment's key" if left == 0 else None,
                models=removed,
                returns_to_deployment_key=left == 0,
            )
    return Response(status_code=204)
