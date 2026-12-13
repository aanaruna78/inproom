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
    confluence_pages,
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


def _audit_denied(actor: runtime.Actor, row: dict[str, Any], tool: str, why: str) -> None:
    audit.record_denied(
        actor.principal,
        ACTION,
        "process_instance",
        str(row["id"]),
        trace_id=actor.trace_id,
        reason=f"{tool}: {why}"[:500],
        project_id=row["project_id"],
    )


class Denied(ApiError):
    """A refusal already audited as `tool.call` (DENIED)."""


def _deny(actor: runtime.Actor, row: dict[str, Any], tool: str, status: int, code: str, why: str) -> ApiError:
    _audit_denied(actor, row, tool, why)
    return Denied(status, code, "The tool cannot run", why, tool=tool)


def _in_scope(conn: Connection, row: dict[str, Any], t: registry.Tool, data: Any) -> str | None:
    """Why the input is outside the tool's declared scope, or None."""
    pid = row["project_id"]
    if t.scope in ("jira", "confluence"):
        table = project_jira_sources if t.scope == "jira" else project_confluence_sources
        found = (
            conn.execute(select(table).where(table.c.id == data.source_id, table.c.project_id == pid))
            .mappings()
            .first()
        )
        if found is None:
            return f"source {data.source_id} is not one of this project's {t.scope} sources"
        if found["status"] != "ACTIVE":
            return f"source {data.source_id} is {found['status'].lower()}"
        # A write target names a page or an issue: it must belong to that source (INPROOM-295).
        page = getattr(data, "page_id", None) if t.kind == "write" else None
        if page is not None:
            c = confluence_pages.c
            status = conn.execute(
                select(c.status).where(c.source_id == data.source_id, c.page_id == page)
            ).scalar()
            if status is None:
                return f"page {page} is not in source {data.source_id}'s space"
            if status != "CURRENT":
                return f"page {page} is {status.lower()} in source {data.source_id}'s space"
        issue = getattr(data, "issue_key", None) if t.kind == "write" else None
        if issue is not None and issue.split("-", 1)[0] != found["jira_key"]:
            return f"issue {issue} is not in Jira project {found['jira_key']}"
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
    """Every check before a call (steps 2 to 6 above). Returns the tool and its parsed input. Every refusal
    is audited as `tool.call` (DENIED), with its code (INPROOM-298)."""
    try:
        return _check(conn, actor, row, name, raw_input, expected_entry, agent=agent)
    except ApiError as err:
        if not isinstance(err, Denied):
            _audit_denied(actor, row, name, f"{err.code}: {err.detail}")
        raise


def _check(
    conn: Connection,
    actor: runtime.Actor,
    row: dict[str, Any],
    name: str,
    raw_input: dict[str, Any],
    expected_entry: int,
    *,
    agent: bool = False,
) -> tuple[registry.Tool, Any]:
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
    if t.kind == "write":  # a write applies its approved proposal: the gates are in writes_gate
        if raw_input:
            raise ApiError(
                422,
                "TOOL_INPUT_INVALID",
                "Invalid tool input",
                f"{name} takes no input: it applies an approved proposal (send `proposal`)",
                errors=[{"path": "input", "message": "must be empty for a write"}],
            )
        return t, None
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
    if t.kind == "write":  # callers send writes to write(): it applies an approved proposal (INPROOM-296)
        raise _deny(
            actor,
            row,
            name,
            409,
            "PROPOSAL_REQUIRED",
            f"{name} applies an approved proposal: name it (entry, version, sha256)",
        )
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
    proposal: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """An agent step's tool call, as the person who started the instance (their memberships re-read now). A
    write names its approved proposal and goes through the same gates and ledger as a person's."""
    from app.authz.guard import authorize
    from app.db import tenant_session

    request = internal_request(trace_id)
    t = registry.get(name)
    if t is not None and t.kind == "write":
        return write(
            request,
            principal,
            project_id,
            instance_id,
            name,
            proposal,
            raw_input,
            expected_entry,
            transports,
            agent=True,
        )
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, "project.read", project_id)
        row = runtime.load(conn, project_id, instance_id)
        actor = runtime.Actor(principal, access.member_roles, trace_id)
        return run(conn, request, actor, row, name, raw_input, expected_entry, transports, agent=True)


# ---------------------------------------------------------------- writes (INPROOM-293)

# A write still `started` this long after its adapter's timeout is treated as unknown: its sender stopped.
IN_FLIGHT_MARGIN_S = 60


def effect_key(proposal_id: Any, tool: str) -> str:
    return f"write:{proposal_id}:{tool}"


def _refuse_write(
    actor: runtime.Actor, row: dict[str, Any], tool: str, status: int, code: str, why: str, **extra: Any
) -> ApiError:
    err = _deny(actor, row, tool, status, code, why)
    err.extra |= extra
    return err


def writes_gate(
    conn: Connection,
    actor: runtime.Actor,
    row: dict[str, Any],
    project: dict[str, Any],
    t: registry.Tool,
    ref: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The write gates: write_mode, the approved proposal (exactly as reviewed, fresh now, of a required
    scope, meeting the stricter of the stage's and the project's quorum and expiry), and its target inside the
    tool's declared scope. Returns the proposal and its parsed target."""
    from datetime import timedelta

    from app.modules.settings import current_settings
    from app.processes import approvals
    from app.tools import writes

    settings = current_settings(conn, row["tenant_id"], project).settings
    if settings.write_mode != "approved_writes":
        why = (
            "the project is draft_only: the approved proposal is the draft, nothing is written"
            if settings.write_mode == "draft_only"
            else "the project is read_only: nothing is written"
        )
        raise _refuse_write(actor, row, t.name, 409, "WRITES_DISABLED", why, write_mode=settings.write_mode)
    try:
        p = proposals.get(conn, row, ref["version"], ref["entry"])
    except ApiError:
        raise _refuse_write(
            actor,
            row,
            t.name,
            409,
            "PROPOSAL_REQUIRED",
            f"no proposal version {ref['version']} at entry {ref['entry']}",
        ) from None
    if p["sha256"] != ref["sha256"]:
        raise _refuse_write(
            actor,
            row,
            t.name,
            409,
            "PROPOSAL_CHANGED",
            "the proposal's hash is not the one named",
            current_sha256=p["sha256"],
        )
    approved = approvals.require(conn, actor, row, p)  # immediately before sending; APPROVAL_STALE if not
    stage = approvals.policy_stage(conn, row, p)
    scope = stage.approval.scope if stage is not None and stage.approval else None
    rules = settings.approvals
    if scope not in rules.required_scopes:
        raise _refuse_write(
            actor,
            row,
            t.name,
            409,
            "APPROVAL_SCOPE_NOT_REQUIRED",
            f"{scope} approvals do not authorize writes here (required: "
            f"{', '.join(rules.required_scopes)})",
        )
    a = approvals.assess(conn, row, stage, p)
    since = approvals.now() - timedelta(hours=rules.expiry_hours)
    recent = {
        v["voter"] for v in a["votes"] if v["decision"] == "approve" and v["fresh"] and v["at"] >= since
    }
    needed = max(a["needed"], rules.min_approvers)
    if len(recent) < needed:
        raise _refuse_write(
            actor,
            row,
            t.name,
            409,
            "APPROVAL_STALE",
            f"{len(recent)} of {needed} approvals within the project's {rules.expiry_hours} hours",
            approval_status="stale",
            reasons=["project approval policy"],
        )
    try:
        target = writes.TARGETS[t.name].model_validate(p["target"] or {})
    except ValidationError as exc:
        raise _refuse_write(
            actor,
            row,
            t.name,
            422,
            "TOOL_TARGET_INVALID",
            f"the approved proposal's target does not suit {t.name}: {exc.errors()[0]['msg']}; "
            "submit a proposal with a valid target",
        ) from None
    if why := _in_scope(conn, row, t, target):
        raise _refuse_write(actor, row, t.name, 403, "TOOL_SCOPE_DENIED", why)
    if not t.available:
        raise ApiError(
            503,
            "TOOL_UNAVAILABLE",
            "Tool unavailable",
            f"{t.name} has no adapter yet",
            tool=t.name,
            retryable=False,
        )
    return p | {"approvers": approved["approvers"]}, target.model_dump(mode="json")


def _effect(conn: Connection, key: str, lock: bool = False) -> dict[str, Any] | None:
    from app.db_schema import process_effects

    stmt = select(process_effects).where(process_effects.c.key == key)
    found = conn.execute(stmt.with_for_update() if lock else stmt).mappings().first()
    return dict(found) if found else None


def _reused(name: str, e: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
    if e["status"] == "succeeded":
        return meta | {"result": e["result"], "ledger": "reused"}
    err = e["error"] or {}
    raise ApiError(
        409,
        "TOOL_WRITE_FAILED",
        "The write failed",
        err.get("message") or "the write failed",
        tool=name,
        retryable=False,
        provider_code=err.get("code"),
        ledger="reused",
    )


def write(
    request: Request,
    principal: Principal,
    project_id: uuid.UUID,
    instance_id: uuid.UUID,
    name: str,
    ref: dict[str, Any] | None,
    raw_input: dict[str, Any],
    expected_entry: int,
    transports: dict[str, Any],
    *,
    agent: bool = False,
) -> dict[str, Any]:
    """Apply an approved proposal with a write tool, at most once on its own:
    1. under the instance lock: every check and gate, then the write recorded as `started`; committed;
    2. the adapter sends the approved body to the approved target, outside any transaction;
    3. under the lock again: the result recorded (`succeeded`, `failed` or `not_sent`), or, when it is not
       known, the instance held (PROCESS_EFFECT_UNKNOWN) for a project admin to settle.
    A write already in the ledger with a result is reused, never sent again."""
    from datetime import timedelta

    from sqlalchemy import func, insert, update

    from app.authz.guard import authorize
    from app.db import tenant_session
    from app.db_schema import process_effects
    from app.processes import approvals
    from app.tools import writes

    trace = getattr(request.state, "trace_id", None)
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, "project.read", project_id)
        row = runtime.load(conn, project_id, instance_id, lock=True)
        actor = runtime.Actor(principal, access.member_roles, trace)
        t, _ = check(conn, actor, row, name, raw_input, expected_entry, agent=agent)
        meta = {"tool": name, "kind": t.kind, "scope": t.scope, "stage": row["stage"], "entry": row["entry"]}
        if t.kind != "write":
            raise _deny(
                actor, row, name, 422, "TOOL_INPUT_INVALID", f"{name} is not a write: send no proposal"
            )
        if ref is None:
            raise _refuse_write(
                actor,
                row,
                name,
                409,
                "PROPOSAL_REQUIRED",
                f"{name} applies an approved proposal: name it (entry, version, sha256)",
            )
        try:
            found = proposals.get(conn, row, ref["version"], ref["entry"])
        except ApiError:
            raise _refuse_write(
                actor,
                row,
                name,
                409,
                "PROPOSAL_REQUIRED",
                f"no proposal version {ref['version']} at entry {ref['entry']}",
            ) from None
        if found["sha256"] != ref["sha256"]:  # before any reuse: a receipt needs the exact proposal too
            raise _refuse_write(
                actor,
                row,
                name,
                409,
                "PROPOSAL_CHANGED",
                "the proposal's hash is not the one named",
                current_sha256=found["sha256"],
            )
        key = effect_key(found["id"], name)
        e = _effect(conn, key, lock=True)
        if e is not None and e["status"] in ("succeeded", "failed"):
            return _reused(name, e, meta | {"proposal": {"entry": ref["entry"], "version": ref["version"]}})
        if e is not None and e["status"] == "started":
            adapter = writes.adapter(name)
            limit = (adapter.timeout_s if adapter else 0) + IN_FLIGHT_MARGIN_S
            if e["sent_at"] is not None and e["sent_at"] > approvals.now() - timedelta(seconds=limit):
                raise ApiError(
                    409,
                    "TOOL_WRITE_IN_PROGRESS",
                    "The write is in progress",
                    f"{name} for this proposal is being sent; try again shortly",
                    tool=name,
                    retryable=True,
                )
            conn.execute(
                update(process_effects).where(process_effects.c.id == e["id"]).values(status="unknown")
            )
            runtime.hold(
                conn,
                actor,
                row,
                runtime.EFFECT_UNKNOWN,
                f"{name}: the sender stopped; whether it was written is unknown",
            )
            held = True
        else:
            held = False
            p, target = writes_gate(conn, actor, row, access.project, t, ref)
            values = {"status": "started", "sent_at": func.now(), "finished_at": None, "error": None}
            if e is None:
                conn.execute(
                    insert(process_effects).values(
                        tenant_id=row["tenant_id"],
                        instance_id=row["id"],
                        key=key,
                        entry=row["entry"],
                        attempt=row["attempt"],
                        action=name,
                        repeatable=False,
                        request_sha256=p["sha256"],
                        proposal_id=p["id"],
                        tool=name,
                        **values,
                    )
                )
            else:  # settled by an admin, or not sent before
                conn.execute(
                    update(process_effects)
                    .where(process_effects.c.id == e["id"])
                    .values(sends=process_effects.c.sends + 1, **values)
                )
    if held:  # committed above: the hold stands whatever happens next
        raise ApiError(
            409,
            runtime.EFFECT_UNKNOWN,
            "Whether the write happened is unknown",
            f"{name}: the instance is held until a project admin settles it",
            tool=name,
        )

    adapter = writes.adapter(name)
    assert adapter is not None
    call = Call(request, principal, project_id, transports)
    outcome: dict[str, Any]
    try:
        result = adapter.send(call, name, target, p["body"], key)
        outcome = {"status": "succeeded", "result": result}
    except writes.Refused as exc:
        outcome = {"status": "failed", "error": {"code": exc.code, "message": exc.message[:300]}}
    except writes.NotSent as exc:
        outcome = {"status": "not_sent", "error": {"code": "NOT_SENT", "message": str(exc)[:300]}}
    except Exception as exc:  # noqa: BLE001 - a timeout or anything unexpected after sending: unknown
        log.warning(
            "tool write result unknown", extra={"tool": name, "key": key, "error": type(exc).__name__}
        )
        outcome = {"status": "unknown", "error": {"code": type(exc).__name__, "message": str(exc)[:300]}}

    with tenant_session(principal.tenant_id) as conn:
        row = runtime.load(conn, project_id, instance_id, lock=True)
        f = process_effects.c
        done = outcome["status"] in ("succeeded", "failed")
        changed = conn.execute(
            update(process_effects)
            .where(f.key == key, f.status == "started")
            .values(
                status=outcome["status"],
                result=outcome.get("result"),
                error=outcome.get("error"),
                finished_at=func.now() if done else None,
            )
        ).rowcount
        actor = runtime.Actor(principal, frozenset(), trace)
        if changed and outcome["status"] == "unknown" and row["status"] == "active":
            runtime.hold(
                conn,
                runtime.system_actor(row["tenant_id"], trace),
                row,
                runtime.EFFECT_UNKNOWN,
                f"{name}: whether it was written is unknown ({outcome['error']['code']})",
            )
        detail = meta | {
            "proposal": {"entry": p["entry"], "version": p["version"], "sha256": p["sha256"]},
            "outcome": outcome["status"],
        }
        runtime._record(conn, actor, "tool.write", row, **detail)
    log.info("tool write", extra={"tool": name, "key": key, "outcome": outcome["status"]})
    if outcome["status"] == "succeeded":
        return meta | {
            "result": outcome["result"],
            "ledger": "sent",
            "proposal": {"entry": p["entry"], "version": p["version"]},
        }
    if outcome["status"] == "failed":
        raise ApiError(
            409,
            "TOOL_WRITE_FAILED",
            "The write failed",
            outcome["error"]["message"],
            tool=name,
            retryable=False,
            provider_code=outcome["error"]["code"],
            ledger="sent",
        )
    if outcome["status"] == "not_sent":
        raise ApiError(
            502,
            "TOOL_PROVIDER_UNAVAILABLE",
            "Nothing was written",
            outcome["error"]["message"],
            tool=name,
            retryable=True,
        )
    raise ApiError(
        409,
        runtime.EFFECT_UNKNOWN,
        "Whether the write happened is unknown",
        f"{name}: the instance is held until a project admin settles it",
        tool=name,
        retryable=False,
    )
