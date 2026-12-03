"""Process definitions by API (INPROOM-274 / story INPROOM-41).

Built-in packages (app.processes.builtin) and the tenant's own versions, read the same way. A tenant admin
publishes the next version of a key; a published version never changes. The same content again (as YAML or
as JSON) is a replay; other content for an existing version is a conflict. Built-in keys are reserved.
Validation is the same as for the built-ins and can run without storing anything.
"""

import hashlib
import json
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Connection, func, insert, select
from sqlalchemy.exc import IntegrityError

from app import audit
from app.api_errors import ApiError, conflict
from app.auth import CurrentPrincipal, Principal
from app.authz import authorize, require_tenant
from app.db import tenant_session
from app.db_schema import outbox_events, process_definitions
from app.idempotency import complete, replay_or_claim, request_fingerprint, validate_key
from app.modules.workspaces import ensure_tenant, is_unique_violation
from app.processes import builtin, validate
from app.processes.schema import Definition, json_schema
from app.processes.validate import DefinitionInvalid, Problem

router = APIRouter(tags=["processes"])
BASE = "/v1/process-definitions"
PERMISSION = "tenant.process.manage"
PROBLEM = {"description": "problem+json"}


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str = Field(max_length=validate.MAX_BYTES, description="The definition, as YAML or JSON text")
    format: Literal["yaml", "json"] = "yaml"


class ProblemOut(BaseModel):
    path: str
    message: str


class Validation(BaseModel):
    valid: bool
    ref: str | None  # key@version when the definition could be read
    problems: list[ProblemOut]


class VersionInfo(BaseModel):
    key: str
    version: int
    name: str
    builtin: bool
    sha256: str
    published_by: str | None  # None for built-ins
    published_at: datetime | None


class VersionDetail(VersionInfo):
    format: str
    source: str
    definition: dict[str, Any]


class ProcessInfo(BaseModel):
    key: str
    name: str  # of the latest version
    builtin: bool
    latest: int
    versions: list[int]


def sha256(d: Definition) -> str:
    """Of the canonical definition: the same content in YAML or JSON has the same hash."""
    canonical = json.dumps(d.model_dump(mode="json", by_alias=True), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def invalid(problems: list[Problem]) -> ApiError:
    return ApiError(
        422,
        "PROCESS_DEFINITION_INVALID",
        "The process definition is not valid",
        f"{len(problems)} problem(s): " + "; ".join(f"{p.path}: {p.message}" for p in problems[:3])[:500],
        errors=[{"path": p.path, "message": p.message} for p in problems[:200]],
    )


def not_found(key: str, version: int | None = None) -> ApiError:
    what = f"{key}@{version}" if version else key
    return ApiError(404, "PROCESS_NOT_FOUND", "Process definition not found", f"No process definition {what}")


def _rows(conn: Connection, key: str | None = None) -> list[dict[str, Any]]:
    p = process_definitions.c
    stmt = select(process_definitions).order_by(p.key, p.version)
    if key is not None:
        stmt = stmt.where(p.key == key)
    return [dict(r) for r in conn.execute(stmt).mappings()]


def tenant_definition(conn: Connection, key: str, version: int) -> Definition | None:
    p = process_definitions.c
    row = conn.execute(select(p.definition).where(p.key == key, p.version == version)).scalar_one_or_none()
    return Definition.model_validate(row) if row is not None else None


def find(conn: Connection, key: str, version: int) -> Definition | None:
    """A built-in or the tenant's own version (RLS: never another tenant's)."""
    return builtin.builtins().get((key, version)) or tenant_definition(conn, key, version)


def _read(payload: Source) -> Definition:
    try:
        return validate.definition(payload.source, f"application/{payload.format}")
    except DefinitionInvalid as exc:
        raise invalid(exc.problems) from None


def _builtin_info(d: Definition) -> VersionInfo:
    return VersionInfo(
        key=d.key,
        version=d.version,
        name=d.name,
        builtin=True,
        sha256=sha256(d),
        published_by=None,
        published_at=None,
    )


def _info(row: dict[str, Any]) -> VersionInfo:
    return VersionInfo(**{k: row[k] for k in VersionInfo.model_fields if k != "builtin"}, builtin=False)


@router.get(BASE + "/schema", summary="The JSON Schema of process definitions (inproom.process/v1)")
def get_schema(principal: CurrentPrincipal) -> dict[str, Any]:
    return json_schema()


@router.post(
    BASE + "/validate",
    response_model=Validation,
    summary="Check a process definition without storing it: every problem, by path",
)
def validate_definition(principal: CurrentPrincipal, payload: Annotated[Source, Body()]) -> Validation:
    try:
        d = validate.definition(payload.source, f"application/{payload.format}")
    except DefinitionInvalid as exc:
        return Validation(
            valid=False, ref=None, problems=[ProblemOut(path=p.path, message=p.message) for p in exc.problems]
        )
    return Validation(valid=True, ref=d.ref, problems=[])


@router.get(BASE, response_model=list[ProcessInfo], summary="Built-in and tenant process definitions")
def list_definitions(principal: CurrentPrincipal) -> list[ProcessInfo]:
    by_key: dict[str, list[tuple[int, str, bool]]] = {}
    for (key, version), d in builtin.builtins().items():
        by_key.setdefault(key, []).append((version, d.name, True))
    with tenant_session(principal.tenant_id) as conn:
        for row in _rows(conn):
            by_key.setdefault(row["key"], []).append((row["version"], row["name"], False))
    out = []
    for key, versions in sorted(by_key.items()):
        versions.sort()
        out.append(
            ProcessInfo(
                key=key,
                name=versions[-1][1],
                builtin=versions[-1][2],
                latest=versions[-1][0],
                versions=[v for v, _, _ in versions],
            )
        )
    return out


@router.get(
    BASE + "/{key}/versions/{version}",
    response_model=VersionDetail,
    summary="One version of a process definition, with its source",
    responses={404: PROBLEM},
)
def get_definition(principal: CurrentPrincipal, key: str, version: int) -> VersionDetail:
    if (d := builtin.builtins().get((key, version))) is not None:
        return VersionDetail(
            **_builtin_info(d).model_dump(),
            format="yaml",
            source=builtin.source(key, version),
            definition=d.model_dump(mode="json", by_alias=True),
        )
    with tenant_session(principal.tenant_id) as conn:
        p = process_definitions.c
        row = (
            conn.execute(select(process_definitions).where(p.key == key, p.version == version))
            .mappings()
            .first()
        )
    if row is None:
        raise not_found(key, version)
    row = dict(row)
    return VersionDetail(
        **_info(row).model_dump(), format=row["format"], source=row["source"], definition=row["definition"]
    )


def _event(conn: Connection, principal: Principal, request: Request, d: Definition, digest: str) -> None:
    payload = {"key": d.key, "version": d.version, "sha256": digest, "name": d.name}
    audit.record(
        conn,
        principal,
        "process.published",
        "process_definition",
        d.ref,
        trace_id=request.state.trace_id,
        payload=payload,
    )
    conn.execute(
        insert(outbox_events).values(tenant_id=principal.tenant_id, type="process.published", payload=payload)
    )


def _existing(conn: Connection, d: Definition, digest: str) -> VersionInfo | None:
    """A replay of the same content, or a conflict with other content, for d's version."""
    p = process_definitions.c
    row = (
        conn.execute(select(process_definitions).where(p.key == d.key, p.version == d.version))
        .mappings()
        .first()
    )
    if row is None:
        return None
    if row["sha256"] != digest:
        raise conflict(
            "PROCESS_VERSION_CONFLICT",
            f"{d.ref} is already published with other content. Published versions never change; publish "
            f"version {d.version + 1} instead",
        )
    return _info(dict(row))


@router.post(
    BASE,
    status_code=201,
    response_model=VersionInfo,
    summary="Publish the next version of a tenant process. Tenant admins. Requires Idempotency-Key",
    responses={s: PROBLEM for s in (400, 403, 409, 422)},
)
def publish(
    request: Request,
    principal: CurrentPrincipal,
    payload: Annotated[Source, Body()],
    idempotency_key: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    require_tenant(principal, PERMISSION, request, target_type="process_definition")
    if not idempotency_key:
        raise ApiError(400, "IDEMPOTENCY_KEY_REQUIRED", "Idempotency-Key required", "Send an Idempotency-Key")
    validate_key(idempotency_key)
    d = _read(payload)
    if d.key in builtin.keys():
        raise conflict(
            "PROCESS_KEY_RESERVED", f"{d.key} is a built-in process. Copy it under a key of your own"
        )
    digest = sha256(d)
    fingerprint = request_fingerprint("POST", BASE, [principal.user_id, d.ref, digest])
    stored = replay_or_claim(principal.tenant_id, idempotency_key, fingerprint)
    if stored is not None:
        return stored
    with complete(principal.tenant_id, idempotency_key) as store:
        with tenant_session(principal.tenant_id) as conn:
            ensure_tenant(conn, principal)
            if (same := _existing(conn, d, digest)) is not None:
                body = same.model_dump(mode="json")
                store(conn, 200, body)
                return JSONResponse(body, status_code=200)
            p = process_definitions.c
            latest = conn.execute(select(func.max(p.version)).where(p.key == d.key)).scalar() or 0
            if d.version != latest + 1:
                raise conflict(
                    "PROCESS_VERSION_CONFLICT",
                    f"The next version of {d.key} is {latest + 1}, not {d.version}",
                )
            if d.migrates_from is not None:
                old = tenant_definition(conn, d.key, d.migrates_from.from_version)
                problems = (
                    [
                        Problem(
                            "migrates_from.from_version",
                            f"{d.key} has no version {d.migrates_from.from_version}",
                        )
                    ]
                    if old is None
                    else validate.check_migration(old, d)
                )
                if problems:
                    raise invalid(problems)
            try:
                with conn.begin_nested():
                    row = dict(
                        conn.execute(
                            insert(process_definitions)
                            .values(
                                tenant_id=principal.tenant_id,
                                key=d.key,
                                version=d.version,
                                name=d.name,
                                source=payload.source,
                                format=payload.format,
                                definition=d.model_dump(mode="json", by_alias=True),
                                sha256=digest,
                                published_by=principal.user_id,
                            )
                            .returning(*process_definitions.c)
                        )
                        .mappings()
                        .one()
                    )
            except IntegrityError as exc:  # published meanwhile by someone else
                if not is_unique_violation(exc, "uq_process_definitions_version"):
                    raise
                same = _existing(conn, d, digest)
                assert same is not None
                body = same.model_dump(mode="json")
                store(conn, 200, body)
                return JSONResponse(body, status_code=200)
            _event(conn, principal, request, d, digest)
            body = _info(row).model_dump(mode="json")
            store(conn, 201, body)
    return JSONResponse(body, status_code=201)


class PinnedProcess(BaseModel):
    key: str
    version: int
    main: bool  # the project's main process (settings.process_package)
    builtin: bool
    name: str
    definition: dict[str, Any]


@router.get(
    "/v1/projects/{project_id}/processes",
    response_model=list[PinnedProcess],
    summary="The process versions the project follows (INPROOM-275)",
    responses={404: PROBLEM},
)
def project_processes(
    request: Request, principal: CurrentPrincipal, project_id: uuid.UUID
) -> list[PinnedProcess]:
    from app.modules.settings import current_settings, split_ref  # late: settings -> processes

    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, "project.read", project_id)
        settings = current_settings(conn, principal.tenant_id, access.project).settings
        main = split_ref(settings.process_package)[0]
        out = []
        for key, version in sorted(settings.processes.items()):
            d = find(conn, key, version)
            if d is None:  # pins are checked when set; a missing one is reported, never invented
                raise not_found(key, version)
            out.append(
                PinnedProcess(
                    key=key,
                    version=version,
                    main=key == main,
                    builtin=(key, version) in builtin.builtins(),
                    name=d.name,
                    definition=d.model_dump(mode="json", by_alias=True),
                )
            )
    return out
