"""Durable process instances (INPROOM-279 / story INPROOM-42).

An instance is one run of a pinned process version. Its state (stage, status, attempt) lives in
`process_instances`. Every change is appended to the journal (`process_steps`), audited and written to the
outbox, in the same transaction. Every move goes through `engine.advance`: the rules are the same for every
process.

Moves cannot race. The caller holds the instance row (`load(..., lock=True)`) and names the stage entry it
acted on (`expected_entry`). The update re-checks the entry too. Of two moves on one entry, exactly one
succeeds; the other gets PROCESS_STATE_CHANGED.

- People end human stages (`end_stage`) and vote on approval stages (`vote`).
- The worker runs agent stages and timers (INPROOM-280); entering an agent stage queues a `process` job.
- Project admins hold, resume and cancel instances.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import ValidationError
from sqlalchemy import Connection, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app import audit
from app.api_errors import ApiError, conflict
from app.auth import Principal
from app.authz import policy
from app.authz.guard import Forbidden
from app.db_schema import (
    outbox_events,
    process_effects,
    process_evidence,
    process_instances,
    process_steps,
    process_votes,
)
from app.models import tasks
from app.processes import catalog, engine
from app.processes.schema import Definition

SYSTEM_ACTOR = "system:process-runtime"
PEOPLE_OUTCOMES = ("done", "rejected")  # timeouts are raised by timers, failures by agent steps
# Hold codes. A hold by an admin can be resumed; an unknown effect must be settled (INPROOM-280).
HELD_BY_ADMIN = "PROCESS_HELD"
EFFECT_UNKNOWN = "PROCESS_EFFECT_UNKNOWN"
ACTOR_REVOKED = "PROCESS_ACTOR_REVOKED"
STAGE_BLOCKED = "PROCESS_STAGE_BLOCKED"  # an agent stage's known result could not move it (INPROOM-284)
_REFUSAL_STATUS = {
    "PROCESS_ACTOR_NOT_ALLOWED": 403,
    "PROCESS_NOT_ACTIVE": 409,
    "PROCESS_VERSION_MISMATCH": 409,
}


@dataclass(frozen=True)
class Actor:
    """Who acts: a person in a project (their token roles and memberships), or the runtime itself."""

    principal: Principal
    member_roles: frozenset[str] = frozenset()
    trace_id: str | None = None
    system: bool = False

    @property
    def user_id(self) -> str:
        return self.principal.user_id

    @property
    def roles(self) -> frozenset[str]:
        """Effective project roles, as the engine checks them. A read-only caller (an auditor, INPROOM-99)
        works on no stage, whatever project roles they hold."""
        if policy.read_only(self.principal.roles):
            return frozenset()
        return policy.effective_project_roles(self.principal.roles, self.member_roles)


def system_actor(tenant_id: uuid.UUID, trace_id: str | None = None) -> Actor:
    return Actor(Principal(user_id=SYSTEM_ACTOR, tenant_id=tenant_id), trace_id=trace_id, system=True)


# ---------------------------------------------------------------- errors


def refused(exc: engine.Refused) -> ApiError:
    return ApiError(_REFUSAL_STATUS.get(exc.code, 422), exc.code, "The process cannot move", exc.detail)


def not_found(instance_id: uuid.UUID) -> ApiError:
    return ApiError(
        404, "PROCESS_INSTANCE_NOT_FOUND", "Process instance not found", f"No process instance {instance_id}"
    )


def _not_active(row: dict[str, Any]) -> ApiError:
    return conflict("PROCESS_NOT_ACTIVE", f"The instance is {row['status']}")


# ---------------------------------------------------------------- reading


def definition_of(conn: Connection, row: dict[str, Any]) -> Definition:
    from app.modules.processes import find  # late: modules.processes -> settings -> ...

    d = find(conn, row["process_key"], row["process_version"])
    if d is None:  # built-ins ship with the code and tenant versions are immutable: this cannot happen
        raise RuntimeError(f"process {row['process_key']}@{row['process_version']} is missing")
    return d


def load(
    conn: Connection, project_id: uuid.UUID, instance_id: uuid.UUID, lock: bool = False
) -> dict[str, Any]:
    p = process_instances.c
    stmt = select(process_instances).where(p.id == instance_id, p.project_id == project_id)
    if lock:
        stmt = stmt.with_for_update()
    row = conn.execute(stmt).mappings().first()
    if row is None:
        raise not_found(instance_id)
    return dict(row)


def evidence(conn: Connection, row: dict[str, Any]) -> list[dict[str, str]]:
    e = process_evidence.c
    stmt = (
        select(e.kind, e.ref, e.added_by)
        .where(e.instance_id == row["id"], e.entry == row["entry"])
        .order_by(e.id)
    )
    return [dict(r) for r in conn.execute(stmt).mappings()]


def votes(conn: Connection, row: dict[str, Any]) -> list[dict[str, Any]]:
    v = process_votes.c
    stmt = (
        select(v.voter, v.decision, v.comment, v.at)
        .where(v.instance_id == row["id"], v.entry == row["entry"])
        .order_by(v.id)
    )
    return [dict(r) for r in conn.execute(stmt).mappings()]


def journal(conn: Connection, instance_id: uuid.UUID) -> list[dict[str, Any]]:
    s = process_steps.c
    stmt = select(process_steps).where(s.instance_id == instance_id).order_by(s.id)
    return [dict(r) for r in conn.execute(stmt).mappings()]


def effects(conn: Connection, instance_id: uuid.UUID) -> list[dict[str, Any]]:
    """Keys and statuses only: results are not shown here."""
    f = process_effects.c
    stmt = (
        select(
            f.key, f.entry, f.attempt, f.action, f.repeatable, f.status, f.sends, f.created_at, f.finished_at
        )
        .where(f.instance_id == instance_id)
        .order_by(f.created_at)
    )
    return [dict(r) for r in conn.execute(stmt).mappings()]


# ---------------------------------------------------------------- writing helpers


def _state(row: dict[str, Any]) -> engine.State:
    return engine.State(
        process=f"{row['process_key']}@{row['process_version']}",
        stage=row["stage"],
        status=row["status"] if row["status"] in ("completed", "failed") else "active",
        attempt=row["attempt"],
    )


def _due(d: Definition, stage_id: str) -> datetime | None:
    s = d.stage(stage_id)
    return datetime.now(UTC) + timedelta(seconds=s.timeout_seconds) if s and s.timeout_seconds else None


def _record(conn: Connection, actor: Actor, action: str, row: dict[str, Any], **payload: Any) -> None:
    """Audit and outbox, in the caller's transaction."""
    body = {"instance_id": str(row["id"]), "process": f"{row['process_key']}@{row['process_version']}"}
    body |= {"stage": row["stage"], "entry": row["entry"], "status": row["status"]} | payload
    audit.record(
        conn,
        actor.principal,
        action,
        "process_instance",
        str(row["id"]),
        trace_id=actor.trace_id,
        payload=body,
        project_id=row["project_id"],
    )
    conn.execute(
        insert(outbox_events).values(
            tenant_id=row["tenant_id"], type=action, payload=body | {"project_id": str(row["project_id"])}
        )
    )


def _journal(
    conn: Connection,
    row: dict[str, Any],
    kind: str,
    actor: Actor,
    *,
    from_stage: str | None = None,
    outcome: str | None = None,
    evidence: list[dict[str, str]] | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        insert(process_steps).values(
            tenant_id=row["tenant_id"],
            instance_id=row["id"],
            kind=kind,
            entry=row["entry"],
            from_stage=from_stage,
            to_stage=row["stage"],
            outcome=outcome,
            status=row["status"],
            attempt=row["attempt"],
            actor=actor.user_id,
            system=actor.system,
            evidence=[{"kind": e["kind"], "ref": e["ref"]} for e in evidence or []],
            detail=detail or {},
        )
    )


def _entered(conn: Connection, row: dict[str, Any], d: Definition, delay_s: int = 0) -> None:
    """An active instance on an agent stage needs the worker: queue its `process` job (one per instance)."""
    from app.sync import queue  # late: sync.queue -> config

    s = d.stage(row["stage"])
    if row["status"] == "active" and s is not None and s.kind == "agent":
        queue.enqueue(
            conn,
            row["tenant_id"],
            row["project_id"],
            "process",
            row["id"],
            reason="manual",
            hints={"entry": row["entry"]},
            run_after=datetime.now(UTC) + timedelta(seconds=delay_s) if delay_s else None,
        )


def _update(conn: Connection, row: dict[str, Any], **values: Any) -> dict[str, Any]:
    """Change the instance only if it is still at the entry and status the caller read under its lock."""
    p = process_instances.c
    out = (
        conn.execute(
            update(process_instances)
            .where(p.id == row["id"], p.entry == row["entry"], p.status == row["status"])
            .values(updated_at=func.now(), **values)
            .returning(*process_instances.c)
        )
        .mappings()
        .first()
    )
    if out is None:
        raise conflict("PROCESS_STATE_CHANGED", "The instance changed meanwhile; read it again")
    return dict(out)


def _expect(row: dict[str, Any], expected_entry: int | None) -> None:
    if row["status"] != "active":
        raise _not_active(row)
    if expected_entry is not None and expected_entry != row["entry"]:
        raise conflict(
            "PROCESS_STATE_CHANGED",
            f"The instance is at stage entry {row['entry']} ({row['stage']}), not {expected_entry}",
        )


def may_work_on(s: Any, roles: frozenset[str]) -> bool:
    """Who works on a stage (INPROOM-281, agreed 2026-12-05): its own roles, the approvers of its scope, or a
    project admin. Agent stages are the worker's."""
    if policy.PROJECT_ADMIN in roles:
        return s.kind != "agent"
    if s.kind == "human":
        return bool(roles & set(s.roles))
    if s.kind == "approval" and s.approval is not None:
        return bool(roles & (policy.APPROVER_SCOPES.get(s.approval.scope, frozenset()) | set(s.roles)))
    return False


# ---------------------------------------------------------------- starting


def check_inputs(d: Definition, inputs: dict[str, Any]) -> dict[str, Any]:
    """Inputs are keyed by agent stage id and checked against that stage's task. Errors name their paths."""
    agents = {s.id: s for s in d.stages if s.kind == "agent" and s.agent}
    errors = [
        {"path": f"inputs.{k}", "message": "not an agent stage of this process"}
        for k in inputs
        if k not in agents
    ]
    out: dict[str, Any] = {}
    for sid, s in agents.items():
        model = tasks.INPUTS.get(s.agent.task)  # type: ignore[union-attr]
        if model is None:
            errors.append({"path": f"inputs.{sid}", "message": f"task {s.agent.task} takes no inputs here"})  # type: ignore[union-attr]
            continue
        try:
            out[sid] = model.model_validate(inputs.get(sid, {})).model_dump(mode="json")
        except ValidationError as exc:
            errors += [
                {"path": ".".join(["inputs", sid, *(str(x) for x in e["loc"])]), "message": e["msg"]}
                for e in exc.errors()
            ]
    if errors:
        raise ApiError(
            422,
            "PROCESS_INPUT_INVALID",
            "The inputs do not suit this process",
            "; ".join(f"{e['path']}: {e['message']}" for e in errors)[:500],
            errors=errors,
        )
    return out


def start(
    conn: Connection, actor: Actor, project: dict[str, Any], key: str, title: str, inputs: dict[str, Any]
) -> dict[str, Any]:
    """Start the project's pinned version of `key`."""
    from app.modules.processes import find  # late, see definition_of
    from app.modules.settings import current_settings
    from app.processes.builtin import RESERVED

    if key in RESERVED:
        raise conflict("PROCESS_RESERVED", f"{key} is started by its feature, not through the process routes")

    settings = current_settings(conn, actor.principal.tenant_id, project).settings
    version = settings.processes.get(key)
    if version is None:
        raise ApiError(
            422, "PROCESS_NOT_PINNED", "The project does not follow this process", f"{key} is not pinned"
        )
    d = find(conn, key, version)
    if d is None:
        raise RuntimeError(f"pinned process {key}@{version} is missing")  # pins are checked when set
    return _insert(conn, actor, project, d, title, check_inputs(d, inputs))


def start_reserved(
    conn: Connection, actor: Actor, project: dict[str, Any], key: str, title: str
) -> dict[str, Any]:
    """Start a reserved built-in (INPROOM-323) at its latest version: its feature drives it, no pin needed."""
    from app.processes.builtin import RESERVED, builtins

    assert key in RESERVED
    version = max(v for k, v in builtins() if k == key)
    return _insert(conn, actor, project, builtins()[(key, version)], title, {})


def _insert(
    conn: Connection, actor: Actor, project: dict[str, Any], d: Any, title: str, checked: dict[str, Any]
) -> dict[str, Any]:
    key, version = d.key, d.version
    first = engine.start(d)
    row = dict(
        conn.execute(
            insert(process_instances)
            .values(
                tenant_id=actor.principal.tenant_id,
                project_id=project["id"],
                process_key=key,
                process_version=version,
                title=title,
                inputs=checked,
                stage=first.stage,
                due_at=_due(d, first.stage),
                started_by=actor.user_id,
                starter_roles=sorted(actor.principal.roles),
            )
            .returning(*process_instances.c)
        )
        .mappings()
        .one()
    )
    _journal(conn, row, "start", actor)
    _record(conn, actor, "process.started", row, title=title)
    _entered(conn, row, d)
    return row


# ---------------------------------------------------------------- moving


def move(
    conn: Connection,
    actor: Actor,
    row: dict[str, Any],
    d: Definition,
    event: engine.Event,
    *,
    detail: dict[str, Any] | None = None,
    retry_delay_s: int = 0,
) -> dict[str, Any]:
    """Apply one event through the engine. The caller holds the row lock and has checked the entry."""
    try:
        new = engine.advance(d, _state(row), event)
    except engine.Refused as exc:
        if exc.code == "PROCESS_ACTOR_NOT_ALLOWED" and not actor.system:
            audit.record_denied(
                actor.principal,
                "process.execute",
                "process_instance",
                str(row["id"]),
                trace_id=actor.trace_id,
                reason=exc.detail,
                project_id=row["project_id"],
            )
        raise refused(exc) from None
    used = evidence(conn, row)
    done = new.status != "active"
    out = _update(
        conn,
        row,
        stage=new.stage,
        status=new.status,
        attempt=new.attempt,
        entry=row["entry"] + 1,
        proposer=None if event.system else actor.user_id,
        due_at=None if done else _due(d, new.stage),
        finished_at=func.now() if done else None,
    )
    _journal(
        conn, out, "move", actor, from_stage=row["stage"], outcome=event.outcome, evidence=used, detail=detail
    )
    _record(conn, actor, "process.advanced", out, outcome=event.outcome, from_stage=row["stage"])
    _entered(conn, out, d, retry_delay_s if out["stage"] == row["stage"] else 0)
    return out


def end_stage(
    conn: Connection, actor: Actor, row: dict[str, Any], outcome: str, expected_entry: int | None
) -> dict[str, Any]:
    """A person ends a human stage."""
    _expect(row, expected_entry)
    d = definition_of(conn, row)
    s = d.stage(row["stage"])
    assert s is not None
    if s.kind != "human":
        how = "by votes" if s.kind == "approval" else "by the worker"
        raise conflict("PROCESS_OUTCOME_INVALID", f"{s.id} is an {s.kind} stage: it moves {how}")
    if outcome not in PEOPLE_OUTCOMES:
        raise ApiError(
            422,
            "PROCESS_OUTCOME_INVALID",
            "The process cannot move",
            "people end a stage with done or rejected",
        )
    kinds = frozenset(e["kind"] for e in evidence(conn, row))
    return move(conn, actor, row, d, engine.Event(outcome, roles=actor.roles, evidence=kinds))


def vote(
    conn: Connection,
    actor: Actor,
    row: dict[str, Any],
    decision: str,
    expected_entry: int | None,
    comment: str | None = None,
    *,
    proposal_version: int | None = None,
    proposal_sha256: str | None = None,
) -> dict[str, Any]:
    """A person approves or rejects the current proposal version of an approval stage, naming the version and
    its SHA-256 as they reviewed it (INPROOM-286). Enough FRESH approvals of that version move the stage on
    `approved` (see app.processes.approvals); one rejection moves it on `rejected`. Whoever ended the previous
    stage, or submitted the version, cannot vote."""
    from app.processes import approvals, proposals  # late: both import this module

    _expect(row, expected_entry)
    d = definition_of(conn, row)
    s = d.stage(row["stage"])
    assert s is not None
    if s.kind != "approval" or s.approval is None:
        raise conflict("PROCESS_OUTCOME_INVALID", f"{s.id} is a {s.kind} stage: it takes no votes")
    p = proposals.latest(conn, row)
    decided = policy.decide(
        actor.principal.roles,
        actor.member_roles,
        "approval.decide",
        scope=s.approval.scope,
        is_proposer=actor.user_id in approvals.proposers(conn, row, p),
    )
    if not decided.allowed:
        audit.record_denied(
            actor.principal,
            "approval.decide",
            "process_instance",
            str(row["id"]),
            trace_id=actor.trace_id,
            reason=decided.reason or "denied",
            project_id=row["project_id"],
        )
        raise Forbidden("approval.decide", decided.code or policy.FORBIDDEN, decided.reason)
    if p is None:
        raise conflict("PROPOSAL_REQUIRED", f"{s.id} has no proposal yet: its proposer submits one first")
    if proposal_version != p["version"] or proposal_sha256 != p["sha256"]:
        raise ApiError(
            409,
            "PROPOSAL_CHANGED",
            "Conflict",
            f"The current proposal is version {p['version']}: review it and vote on it",
            current_version=p["version"],
            current_sha256=p["sha256"],
        )
    if problems := approvals.proposal_problems(conn, row, p):
        raise ApiError(
            409,
            "PROPOSAL_STALE",
            "Conflict",
            f"Version {p['version']} cannot be approved: {'; '.join(problems)}"[:500] + ". Resubmit it",
            reasons=problems,
        )
    if approvals.has_counted_vote(conn, row, s.approval.scope, p, actor.user_id):
        raise conflict("PROCESS_VOTE_DUPLICATE", f"You already voted on version {p['version']} of {s.id}")
    conn.execute(
        insert(process_votes).values(
            tenant_id=row["tenant_id"],
            instance_id=row["id"],
            entry=row["entry"],
            stage=row["stage"],
            voter=actor.user_id,
            decision=decision,
            comment=comment,
            proposal_id=p["id"],
            proposal_sha256=p["sha256"],
            voter_roles=sorted(actor.principal.roles),
            expires_at=approvals.now() + timedelta(seconds=s.approval.expiry),
        )
    )
    bound = {"proposal": p["version"], "sha256": p["sha256"]}
    _record(conn, actor, "process.voted", row, decision=decision, **bound)
    kinds = frozenset(e["kind"] for e in evidence(conn, row))
    if decision == "reject":
        event = engine.Event("rejected", roles=actor.roles, evidence=kinds)
        return move(conn, actor, row, d, event, detail=bound)
    if approvals.assess(conn, row, s, p)["status"] != "approved":
        return row
    approved = approvals.require(conn, actor, row, p)
    event = engine.Event("approved", roles=actor.roles, evidence=kinds, approvals=len(approved["approvers"]))
    return move(conn, actor, row, d, event, detail=bound | {"approvers": approved["approvers"]})


def add_evidence(
    conn: Connection, actor: Actor, row: dict[str, Any], kind: str, ref: str, expected_entry: int | None
) -> dict[str, Any]:
    """Attach evidence to the current stage entry. Attaching the same reference again changes nothing."""
    _expect(row, expected_entry)
    d = definition_of(conn, row)
    s = d.stage(row["stage"])
    assert s is not None
    if not may_work_on(s, actor.roles):
        audit.record_denied(
            actor.principal,
            "process.execute",
            "process_instance",
            str(row["id"]),
            trace_id=actor.trace_id,
            reason=f"no role on stage {s.id}",
            project_id=row["project_id"],
        )
        raise ApiError(
            403,
            "PROCESS_ACTOR_NOT_ALLOWED",
            "The process cannot move",
            f"only {s.id}'s roles add its evidence",
        )
    if kind not in catalog.EVIDENCE:
        raise ApiError(
            422, "PROCESS_EVIDENCE_INVALID", "Unknown evidence kind", f"{kind} is not an evidence kind"
        )
    added = conn.execute(
        pg_insert(process_evidence)
        .values(
            tenant_id=row["tenant_id"],
            instance_id=row["id"],
            entry=row["entry"],
            kind=kind,
            ref=ref,
            added_by=actor.user_id,
        )
        .on_conflict_do_nothing(constraint="uq_process_evidence")
        .returning(process_evidence.c.id)
    ).first()
    if added is not None:
        _record(conn, actor, "process.evidence.added", row, kind=kind)
    return row


# ---------------------------------------------------------------- holds


def hold(conn: Connection, actor: Actor, row: dict[str, Any], code: str, message: str) -> dict[str, Any]:
    """Stop an active instance: no agent step runs and no timer fires until it is resumed or settled."""
    if row["status"] != "active":
        raise _not_active(row)
    out = _update(
        conn, row, status="held", hold={"code": code, "message": message[:500], "by": actor.user_id}
    )
    _journal(conn, out, "hold", actor, detail={"code": code, "message": message[:500]})
    _record(conn, actor, "process.held", out, code=code)
    return out


def resume(conn: Connection, actor: Actor, row: dict[str, Any], reason: str) -> dict[str, Any]:
    if row["status"] != "held":
        raise conflict("PROCESS_NOT_HELD", f"The instance is {row['status']}")
    if (row["hold"] or {}).get("code") == EFFECT_UNKNOWN:
        raise conflict(EFFECT_UNKNOWN, "An action's result is unknown: settle it instead of resuming")
    out = _update(conn, row, status="active", hold=None)
    _journal(conn, out, "resume", actor, detail={"reason": reason[:500]})
    _record(conn, actor, "process.resumed", out)
    _entered(conn, out, definition_of(conn, out))
    return out


def cancel(conn: Connection, actor: Actor, row: dict[str, Any], reason: str) -> dict[str, Any]:
    if row["status"] not in ("active", "held"):
        raise _not_active(row)
    out = _update(conn, row, status="cancelled", hold=None, due_at=None, finished_at=func.now())
    _journal(conn, out, "cancel", actor, detail={"reason": reason[:500]})
    _record(conn, actor, "process.cancelled", out)
    return out


def settle(
    conn: Connection,
    actor: Actor,
    row: dict[str, Any],
    decision: str,
    reason: str,
    *,
    key: str | None = None,
    result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A project admin settles an action whose result is unknown (INPROOM-280).
    - send_again: the worker sends it once more; the person accepts that it may then have been done twice;
    - fail: the stage ends with `failed`, so the definition's retries or its failed transition apply;
    - succeeded (tool writes only, INPROOM-332): it was done, with `result`, as the caller checked. `key`
      names the effect the caller settles; any other unknown effect is refused."""
    if decision == "succeeded" and (result is None or key is None):
        raise ValueError("a write settled as succeeded needs its key and result")
    if row["status"] != "held" or (row["hold"] or {}).get("code") != EFFECT_UNKNOWN:
        raise conflict("PROCESS_NOTHING_TO_SETTLE", "No action of this instance has an unknown result")
    f = process_effects.c
    effect = (
        conn.execute(
            select(process_effects)
            .where(f.instance_id == row["id"], f.entry == row["entry"], f.status == "unknown")
            .with_for_update()
        )
        .mappings()
        .first()
    )
    if effect is None:  # the hold says unknown, so the ledger has the row; never guess
        raise conflict("PROCESS_NOTHING_TO_SETTLE", "No action of this instance has an unknown result")
    if key is not None and effect["key"] != key:
        raise conflict("PROCESS_NOTHING_TO_SETTLE", "That action's result is not the unknown one")
    if decision == "succeeded" and effect["tool"] is None:
        raise conflict("PROCESS_OUTCOME_INVALID", "Only a tool write can be settled as done")
    from app.evidence.redact import scrub_text

    reason = scrub_text(reason)  # scrubbed at write (INPROOM-299)
    status = {"send_again": "settled", "succeeded": "succeeded"}.get(decision, "failed")
    error = None if status != "failed" else {"code": "SETTLED_AS_FAILED", "message": reason[:300]}
    conn.execute(
        update(process_effects)
        .where(f.id == effect["id"])
        .values(
            status=status,
            error=error,
            finished_at=None if status == "settled" else func.now(),
            **({"result": result} if status == "succeeded" else {}),
        )
    )
    out = _update(conn, row, status="active", hold=None)
    detail = {"decision": decision, "effect": effect["key"], "reason": reason[:500]}
    _journal(conn, out, "settle", actor, detail=detail)
    _record(conn, actor, "process.settled", out, decision=decision, effect=effect["key"])
    if effect["tool"] is not None:
        # A tool write (INPROOM-293): its stage is a person's. send_again lets the next call send it once
        # more; fail records it as not done. Neither moves the stage. Its evidence chain records the
        # settlement (INPROOM-299).
        from app.evidence import tool_writes as evidence

        evidence.settled(conn, out, effect["key"], evidence.person(actor), decision, reason)
        return out
    d = definition_of(conn, out)
    if decision == "send_again":
        _entered(conn, out, d)
        return out
    s = d.stage(out["stage"])
    backoff = s.agent.retry.backoff_seconds if s and s.agent else 0
    event = engine.Event("failed", system=True)
    return move(conn, system_actor(row["tenant_id"], actor.trace_id), out, d, event, retry_delay_s=backoff)


# ---------------------------------------------------------------- migrating running instances


def _in_flight(conn: Connection, row: dict[str, Any]) -> bool:
    """An action of the current entry was recorded as started and has no result yet. The worker records it
    under the instance lock the caller holds, so a call that has begun is always seen here."""
    f = process_effects.c
    stmt = select(func.count()).where(
        f.instance_id == row["id"], f.entry == row["entry"], f.status == "started"
    )
    return conn.execute(stmt).scalar_one() > 0


def migrate_instances(
    conn: Connection, actor: Actor, project: dict[str, Any], key: str, ids: list[uuid.UUID] | None
) -> list[dict[str, Any]]:
    """Move running (active or held) instances of `key` to the project's pinned version, one version step at a
    time along each step's `migrates_from` mapping (INPROOM-281). Instances never move on their own when a pin
    changes. An instance that cannot be placed, or whose action result is unknown, stays as it was."""
    from app.modules.processes import find  # late, see definition_of
    from app.modules.settings import current_settings

    target = current_settings(conn, actor.principal.tenant_id, project).settings.processes.get(key)
    if target is None:
        raise ApiError(
            422, "PROCESS_NOT_PINNED", "The project does not follow this process", f"{key} is not pinned"
        )
    p = process_instances.c
    stmt = (
        select(process_instances)
        .where(p.project_id == project["id"], p.process_key == key, p.status.in_(("active", "held")))
        .order_by(p.created_at, p.id)
        .with_for_update()
    )
    if ids is not None:
        stmt = stmt.where(p.id.in_(ids))
    rows = [dict(r) for r in conn.execute(stmt).mappings()]
    results: list[dict[str, Any]] = []
    found = {r["id"] for r in rows}
    results += [
        {"id": i, "result": "not_found", "detail": "no running instance of this process"}
        for i in ids or []
        if i not in found
    ]
    for row in rows:
        base = {
            "id": row["id"],
            "from_process": f"{key}@{row['process_version']}",
            "to_process": f"{key}@{target}",
        }
        if row["process_version"] >= target:
            results.append(base | {"result": "unchanged", "detail": "already on the pinned version"})
            continue
        if (row["hold"] or {}).get("code") == EFFECT_UNKNOWN:
            results.append(
                base | {"result": "refused", "detail": "an action's result is unknown: settle it first"}
            )
            continue
        if _in_flight(conn, row):  # INPROOM-283: moving it now would run its paid action again
            results.append(
                base
                | {"result": "refused", "detail": "an agent action is in flight: migrate after it finishes"}
            )
            continue
        state = _state(row)
        try:
            for version in range(row["process_version"], target):
                old, new = find(conn, key, version), find(conn, key, version + 1)
                if old is None or new is None:
                    raise engine.Refused("PROCESS_MIGRATION_MISSING", f"{key}@{version + 1} does not exist")
                state = engine.migrate(state, old, new)
        except engine.Refused as exc:
            results.append(base | {"result": "refused", "detail": exc.detail})
            continue
        d = new
        done = state.status == "completed"
        out = _update(
            conn,
            row,
            process_version=target,
            stage=state.stage,
            attempt=1,
            entry=row["entry"] + 1,
            status="completed" if done else row["status"],
            due_at=None if done else _due(d, state.stage),
            finished_at=func.now() if done else None,
        )
        detail = {"from_version": row["process_version"], "to_version": target, "from_stage": row["stage"]}
        _journal(conn, out, "migrate", actor, from_stage=row["stage"], detail=detail)
        _record(conn, actor, "process.migrated", out, **detail)
        _entered(conn, out, d)
        results.append(base | {"result": "migrated", "stage": out["stage"]})
    return results
