"""Process steps on the worker (INPROOM-280 / story INPROOM-42).

A `process` job on the sync queue does one thing for one instance, under the job's lease:
- a timer: if the instance is active and its stage is overdue, it raises `timeout` (system);
- an agent step: it runs the stage's task as the person who started the instance, after re-checking their
  access. If they lost it, the instance is held (PROCESS_ACTOR_REVOKED).

The effect ledger makes sure no external action is done twice. Each action has a deterministic key (instance,
stage entry, attempt, task):
1. Under the instance lock, the action is recorded as `started` before it is sent; the transaction commits.
2. The task runs, outside any transaction.
3. In one transaction, with the lease checked first, the result is recorded and the instance moves.

When a job finds its action already in the ledger (`ledger_action`):
- `succeeded` or `failed`: the result is reused, never sent again;
- `started` (a worker stopped between 1 and 3): sent again only if the action is safe to repeat; otherwise
  the instance is held (PROCESS_EFFECT_UNKNOWN) for a project admin to settle. A model task is never safe
  to repeat: it is paid;
- `settled`: a person chose to send it once more;
- `unknown`: the instance is already held.
"""

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Connection, func, insert, select, update

from app.api_errors import ApiError
from app.auth import Principal
from app.authz import policy
from app.authz.guard import member_roles
from app.db import tenant_session
from app.db_schema import process_effects, process_instances, sync_jobs
from app.processes import engine, runtime
from app.sync import queue
from app.sync.worker import JobContext, handler

REPEATABLE: frozenset[str] = frozenset()  # actions safe to send twice; a model task is paid, so not one
BUSY_RETRY_S = 30


def ledger_action(status: str | None, repeatable: bool) -> str:
    """send, reuse, hold or wait: what a job does with an action that has this ledger status."""
    if status is None or status == "settled":
        return "send"
    if status in ("succeeded", "failed"):
        return "reuse"
    if status == "started":
        return "send" if repeatable else "hold"
    return "wait"  # unknown: held, a person decides


def effect_key(row: dict[str, Any], action: str) -> str:
    return f"{row['id']}:{row['entry']}:{row['attempt']}:{action}"


def starter(conn: Connection, row: dict[str, Any]) -> Principal | None:
    """The person who started the instance, if they may still run it: their tenant roles from the start, and
    their project memberships now."""
    principal = Principal(
        user_id=row["started_by"], tenant_id=row["tenant_id"], roles=frozenset(row["starter_roles"])
    )
    mine = member_roles(conn, row["tenant_id"], row["project_id"], row["started_by"])
    if not policy.can_see_project(principal.roles, mine):
        return None
    if not policy.decide(principal.roles, mine, "process.execute").allowed:
        return None
    return principal


def _lock(conn: Connection, job: dict[str, Any]) -> dict[str, Any] | None:
    p = process_instances.c
    stmt = select(process_instances).where(p.id == job["source_id"]).with_for_update()
    row = conn.execute(stmt).mappings().first()
    return dict(row) if row else None


def _effect(conn: Connection, key: str) -> dict[str, Any] | None:
    f = process_effects.c
    row = conn.execute(select(process_effects).where(f.key == key).with_for_update()).mappings().first()
    return dict(row) if row else None


def _busy_elsewhere(conn: Connection, job: dict[str, Any]) -> bool:
    """Another process job of this instance still holds a live lease: its action is in flight, not lost."""
    j = sync_jobs.c
    stmt = select(func.count()).where(
        j.source_kind == "process",
        j.source_id == job["source_id"],
        j.status == "RUNNING",
        j.id != job["id"],
        j.locked_until > func.now(),
    )
    return conn.execute(stmt).scalar_one() > 0


def _backoff(d: Any, stage_id: str) -> int:
    s = d.stage(stage_id)
    return s.agent.retry.backoff_seconds if s is not None and s.agent else 0


def _apply(
    conn: Connection, row: dict[str, Any], d: Any, outcome: str, key: str, trace: str, **detail: Any
) -> dict[str, Any]:
    actor = runtime.system_actor(row["tenant_id"], trace)
    event = engine.Event(outcome, system=True)
    try:
        out = runtime.move(
            conn,
            actor,
            row,
            d,
            event,
            detail={"effect": key} | detail,
            retry_delay_s=_backoff(d, row["stage"]),
        )
    except ApiError as exc:  # the engine refused (it writes nothing first): keep the result, a person decides
        runtime.hold(conn, actor, row, runtime.STAGE_BLOCKED, f"{outcome} was refused: {exc.detail}"[:500])
        return {"held": runtime.STAGE_BLOCKED, "refused": exc.code}
    return {"moved": outcome, "stage": out["stage"], "status": out["status"]}


def _plan(ctx: JobContext) -> dict[str, Any]:
    """Phase 1, under the instance lock: settle what needs no sending, or record the action as started."""
    job, trace = ctx.job, ctx.trace_id
    with tenant_session(ctx.tenant) as conn:
        row = _lock(conn, job)
        if row is None or row["status"] != "active":
            queue.finish(conn, job, {"skipped": "not active"})
            return {"done": {"skipped": "not active"}}
        d = runtime.definition_of(conn, row)
        if row["due_at"] is not None and row["due_at"] <= datetime.now(UTC):
            actor = runtime.system_actor(ctx.tenant, trace)
            out = runtime.move(
                conn, actor, row, d, engine.Event("timeout", system=True), detail={"timer": True}
            )
            result = {"moved": "timeout", "stage": out["stage"], "status": out["status"]}
            queue.finish(conn, job, result)
            return {"done": result}
        s = d.stage(row["stage"])
        if s is None or s.kind != "agent" or s.agent is None:
            queue.finish(conn, job, {"skipped": "no agent step"})
            return {"done": {"skipped": "no agent step"}}
        principal = starter(conn, row)
        if principal is None:
            runtime.hold(
                conn,
                runtime.system_actor(ctx.tenant, trace),
                row,
                runtime.ACTOR_REVOKED,
                f"{row['started_by']} may no longer run this process",
            )
            queue.finish(conn, job, {"held": runtime.ACTOR_REVOKED})
            return {"done": {"held": runtime.ACTOR_REVOKED}}
        task = s.agent.task
        key = effect_key(row, task)
        effect = _effect(conn, key)
        action = ledger_action(effect["status"] if effect else None, task in REPEATABLE)
        if action == "reuse":
            assert effect is not None
            outcome = "done" if effect["status"] == "succeeded" else "failed"
            result = _apply(conn, row, d, outcome, key, trace, reused=True)
            queue.finish(conn, job, result)
            return {"done": result}
        if action == "wait":
            queue.finish(conn, job, {"skipped": "waiting for a person"})
            return {"done": {"skipped": "waiting for a person"}}
        if effect is not None and effect["status"] == "started" and _busy_elsewhere(conn, job):
            status = queue.retry(
                conn, job, {"code": "PROCESS_STEP_BUSY", "message": "in flight"}, BUSY_RETRY_S, False
            )
            return {"done": {"retry": status}}
        if action == "hold":
            assert effect is not None
            conn.execute(
                update(process_effects).where(process_effects.c.id == effect["id"]).values(status="unknown")
            )
            runtime.hold(
                conn,
                runtime.system_actor(ctx.tenant, trace),
                row,
                runtime.EFFECT_UNKNOWN,
                f"{task} was started at attempt {row['attempt']} and its result is unknown",
            )
            queue.finish(conn, job, {"held": runtime.EFFECT_UNKNOWN, "effect": key})
            return {"done": {"held": runtime.EFFECT_UNKNOWN}}
        payload = row["inputs"].get(s.id, {})
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        if effect is None:
            conn.execute(
                insert(process_effects).values(
                    tenant_id=row["tenant_id"],
                    instance_id=row["id"],
                    key=key,
                    entry=row["entry"],
                    attempt=row["attempt"],
                    action=task,
                    repeatable=task in REPEATABLE,
                    request_sha256=digest,
                )
            )
        else:
            conn.execute(
                update(process_effects)
                .where(process_effects.c.id == effect["id"])
                .values(status="started", sends=process_effects.c.sends + 1, error=None)
            )
        queue.still_ours(conn, job)
        return {
            "send": {
                "principal": principal,
                "project_id": row["project_id"],
                "task": task,
                "payload": payload,
                "key": key,
                "entry": row["entry"],
            }
        }


def _send(step: dict[str, Any], trace: str) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None]:
    """Phase 2, outside any transaction. A refusal or provider failure is a known `failed`; anything else
    (a crash, a bug) propagates: the action stays `started`, and the next job holds the instance."""
    from app.modules.models import run_as  # late: modules.models -> knowledge -> ...

    try:
        body = run_as(step["principal"], step["project_id"], step["task"], step["payload"], trace)
    except ApiError as exc:
        return "failed", None, {"code": exc.code, "message": (exc.detail or exc.title)[:300]}
    # Metadata only, as for every model call (INPROOM-37): the answer itself is not kept in the ledger.
    kept = {"call_id": str(body["call_id"]), "status": body["status"], "citations": len(body["citations"])}
    return "done", kept, None


@handler("process")
def run_step(ctx: JobContext) -> dict[str, Any]:
    planned = _plan(ctx)
    if "done" in planned:
        return planned["done"]
    step = planned["send"]
    outcome, result, error = _send(step, ctx.trace_id)
    # Phase 3: the result and the move commit together, and only while the lease is still ours.
    with tenant_session(ctx.tenant) as conn:
        queue.still_ours(conn, ctx.job)
        f = process_effects.c
        conn.execute(
            update(process_effects)
            .where(f.key == step["key"])
            .values(
                status="succeeded" if outcome == "done" else "failed",
                result=result,
                error=error,
                finished_at=func.now(),
            )
        )
        row = _lock(conn, ctx.job)
        summary: dict[str, Any] = {"effect": step["key"], "outcome": outcome}
        if row is not None and row["status"] == "active" and row["entry"] == step["entry"]:
            summary |= _apply(conn, row, runtime.definition_of(conn, row), outcome, step["key"], ctx.trace_id)
        else:  # held, cancelled or moved meanwhile: keep the result; it is reused if the instance comes back
            summary |= {"moved": None}
        queue.finish(conn, ctx.job, summary)
    return summary
