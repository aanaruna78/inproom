"""The scoped tool broker (INPROOM-292 / story INPROOM-44, agreed 2026-12-13).

Every tool call belongs to a process instance's current stage entry. Immediately before a call runs, in
this order:
1. tenant, project and instance (the caller's route authorizes `project.read` and loads the instance);
2. the expected entry is the current one, and the instance is active;
3. the tool exists and is on the stage's `tools` list;
4. the caller may act on the stage: its roles, its approvers or a project admin for a person, and the agent
   stage itself for an agent step (acting as the person who started the instance). A read-only caller never;
5. the tool's own permission;
6. the input matches the tool's schema, and stays inside its declared scope: the project's selected, active
   sources, or its knowledge.

Nothing is called, and no credential is opened, before every check passes. Every denial is audited as
`tool.call` (DENIED); every call that runs is audited with its outcome. Payloads and results are never
audited. Writes run exactly an approved proposal (INPROOM-293); until then they answer TOOL_UNAVAILABLE.
"""

import logging
import uuid
from typing import Any

import httpx
from pydantic import ValidationError
from sqlalchemy import Connection, select
from starlette.requests import Request

from app import audit
from app.api_errors import ApiError, conflict
from app.auth import Principal
from app.authz import policy
from app.db_schema import (
    knowledge_chunks,
    project_confluence_sources,
    project_jira_sources,
    project_repositories,
)
from app.processes import proposals, runtime
from app.tools import registry
from app.tools.reads import Call

log = logging.getLogger("inproom.tools")

ACTION = "tool.call"
# Reader errors -> the broker's codes; each says whether trying again may help.
_PROVIDER = {
    "CREDENTIAL_INVALID": (409, "TOOL_CREDENTIAL_INVALID", False),
    "NOT_FOUND_OR_NO_ACCESS": (404, "TOOL_NOT_FOUND_OR_NO_ACCESS", False),
    "PROVIDER_RATE_LIMITED": (429, "TOOL_RATE_LIMITED", True),
    "PROVIDER_UNAVAILABLE": (502, "TOOL_PROVIDER_UNAVAILABLE", True),
    "PROVIDER_ERROR": (502, "TOOL_PROVIDER_UNAVAILABLE", True),
}


def _deny(actor: runtime.Actor, row: dict[str, Any], tool: str, status: int, code: str, why: str) -> ApiError:
    audit.record_denied(
        actor.principal,
        ACTION,
        "process_instance",
        str(row["id"]),
        trace_id=actor.trace_id,
        reason=f"{tool}: {why}"[:500],
        project_id=row["project_id"],
    )
    return ApiError(status, code, "The tool cannot run", why, tool=tool)


def _in_scope(conn: Connection, row: dict[str, Any], t: registry.Tool, data: Any) -> str | None:
    """Why the input is outside the tool's declared scope, or None."""
    pid = row["project_id"]
    if t.scope in ("jira", "confluence"):
        table = project_jira_sources if t.scope == "jira" else project_confluence_sources
        status = conn.execute(
            select(table.c.status).where(table.c.id == data.source_id, table.c.project_id == pid)
        ).scalar()
        if status is None:
            return f"source {data.source_id} is not one of this project's {t.scope} sources"
        if status != "ACTIVE":
            return f"source {data.source_id} is {status.lower()}"
    elif t.scope == "git" and getattr(data, "repository", None):
        r = project_repositories.c
        status = conn.execute(
            select(r.status).where(r.project_id == pid, r.full_name == data.repository)
        ).scalar()
        if status != "ACTIVE":
            return f"repository {data.repository} is not one of this project's active repositories"
    elif t.scope == "knowledge" and getattr(data, "source_ids", None):
        k = knowledge_chunks.c
        known = set(
            conn.execute(
                select(k.source_id).distinct().where(k.project_id == pid, k.source_id.in_(data.source_ids))
            ).scalars()
        )
        outside = [str(s) for s in data.source_ids if s not in known]
        if outside:
            return f"sources {', '.join(outside[:5])} are not in this project's knowledge"
    return None


def check(
    conn: Connection,
    actor: runtime.Actor,
    row: dict[str, Any],
    name: str,
    raw_input: dict[str, Any],
    expected_entry: int,
    *,
    agent: bool = False,
) -> tuple[registry.Tool, Any]:
    """Every check before a call (steps 2 to 6 above). Returns the tool and its parsed input."""
    runtime._expect(row, expected_entry)
    if row["status"] != "active":
        raise conflict("PROCESS_NOT_ACTIVE", f"The instance is {row['status']}")
    t = registry.get(name)
    if t is None:
        raise _deny(actor, row, name, 404, "TOOL_UNKNOWN", f"{name} is not a tool")
    s = runtime.definition_of(conn, row).stage(row["stage"])
    assert s is not None
    if name not in s.tools:
        raise _deny(actor, row, name, 403, "TOOL_NOT_ON_STAGE", f"{name} is not on stage {s.id}'s tools")
    if policy.read_only(actor.principal.roles):
        raise _deny(actor, row, name, 403, "PROCESS_ACTOR_NOT_ALLOWED", "a read-only caller runs no tool")
    on_stage = s.kind == "agent" if agent else runtime.may_work_on(s, actor.roles)
    if not on_stage:
        why = f"{s.id} is not an agent stage" if agent else f"no role on stage {s.id}"
        raise _deny(actor, row, name, 403, "PROCESS_ACTOR_NOT_ALLOWED", why)
    if t.permission not in policy.project_permissions(actor.principal.roles, actor.member_roles):
        raise _deny(actor, row, name, 403, "FORBIDDEN", f"{name} needs {t.permission}")
    if errors := proposals.unstorable(raw_input, "input"):
        raise ApiError(422, "TOOL_INPUT_INVALID", "Invalid tool input", errors[0]["message"], errors=errors)
    try:
        data = t.input.model_validate(raw_input)
    except ValidationError as exc:
        errors = [
            {"path": ".".join(["input", *(str(p) for p in e["loc"])]), "message": e["msg"]}
            for e in exc.errors()[:20]
        ]
        raise ApiError(
            422, "TOOL_INPUT_INVALID", "Invalid tool input", f"{name}: {errors[0]['message']}", errors=errors
        ) from None
    if why := _in_scope(conn, row, t, data):
        raise _deny(actor, row, name, 403, "TOOL_SCOPE_DENIED", why)
    if not t.available:
        raise ApiError(503, "TOOL_UNAVAILABLE", "Tool unavailable", f"{name} has no adapter yet", tool=name)
    return t, data


def _mapped(name: str, exc: Exception) -> ApiError:
    if isinstance(exc, httpx.TimeoutException):
        return ApiError(
            504, "TOOL_TIMEOUT", "Tool timed out", f"{name} timed out; try again", tool=name, retryable=True
        )
    assert isinstance(exc, ApiError)
    if exc.code in _PROVIDER:
        status, code, retryable = _PROVIDER[exc.code]
        return ApiError(
            status,
            code,
            exc.title,
            exc.detail,
            headers=exc.headers,
            **(exc.extra | {"tool": name, "retryable": retryable, "provider_code": exc.code}),
        )
    retryable = exc.status in (502, 503, 504)
    return ApiError(
        exc.status,
        exc.code,
        exc.title,
        exc.detail,
        headers=exc.headers,
        **(exc.extra | {"tool": name, "retryable": retryable}),
    )


def run(
    conn: Connection,
    request: Request,
    actor: runtime.Actor,
    row: dict[str, Any],
    name: str,
    raw_input: dict[str, Any],
    expected_entry: int,
    transports: dict[str, Any],
    *,
    agent: bool = False,
) -> dict[str, Any]:
    """Check, then run a read tool; its outcome is audited. `conn` is the caller's transaction: the reader
    runs in its own, so nothing here holds the instance while a provider answers."""
    t, data = check(conn, actor, row, name, raw_input, expected_entry, agent=agent)
    meta = {"tool": name, "kind": t.kind, "scope": t.scope, "stage": row["stage"], "entry": row["entry"]}
    call = Call(request, actor.principal, row["project_id"], transports)
    try:
        assert t.adapter is not None
        result = t.adapter(call, data)
    except (ApiError, httpx.TimeoutException) as exc:
        err = _mapped(name, exc)
        audit.record_standalone(
            actor.principal,
            ACTION,
            "process_instance",
            str(row["id"]),
            outcome="FAILED",
            trace_id=actor.trace_id,
            reason=f"{name}: {err.code}",
            project_id=row["project_id"],
        )
        log.info("tool call failed", extra={"tool": name, "instance_id": str(row["id"]), "code": err.code})
        raise err from None
    audit.record(
        conn,
        actor.principal,
        ACTION,
        "process_instance",
        str(row["id"]),
        trace_id=actor.trace_id,
        payload=meta,
        project_id=row["project_id"],
    )
    log.info("tool call", extra={"tool": name, "instance_id": str(row["id"]), "entry": row["entry"]})
    return meta | {"result": result}


def internal_request(trace_id: str | None = None) -> Request:
    """The request an agent step's tool call carries: no client, only its trace id."""
    r = Request(
        {"type": "http", "method": "POST", "path": "/internal/tools", "headers": [], "query_string": b""}
    )
    r.state.trace_id = trace_id
    return r


def for_agent(
    principal: Principal,
    project_id: uuid.UUID,
    instance_id: uuid.UUID,
    name: str,
    raw_input: dict[str, Any],
    expected_entry: int,
    transports: dict[str, Any],
    trace_id: str | None = None,
) -> dict[str, Any]:
    """An agent step's tool call, as the person who started the instance (their memberships re-read now)."""
    from app.authz.guard import authorize
    from app.db import tenant_session

    request = internal_request(trace_id)
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, "project.read", project_id)
        row = runtime.load(conn, project_id, instance_id)
        actor = runtime.Actor(principal, access.member_roles, trace_id)
        return run(conn, request, actor, row, name, raw_input, expected_entry, transports, agent=True)
