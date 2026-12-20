"""The `breakdown_publish` job (INPROOM-331 / story INPROOM-49): sends a publish run's items to Jira.

Each step, under the run lock, picks the next item whose parent is done (tree order), and sends it through
the tool broker as the run's publisher. The publisher's tenant roles are from the start, and their project
roles are checked again for every item: a publisher who lost the right stops the run. The broker sends it,
records it and keeps its receipt (INPROOM-330), so a step that crashes resumes through the ledger: the write
is reused, looked up or held, never sent twice. Outcomes:
- done: the key and link, and the node's `published_key`;
- refused by Jira (a conflict, a moved issue, an invalid field): failed with the reason, children blocked;
- not sent (a rate limit, Jira unavailable): waiting until Retry-After or a backoff, then sent again; after
  MAX_WAITS the item fails as JIRA_UNAVAILABLE, and posting publish again resumes it;
- unknown and not found: held, and the run with it, until a project admin settles it;
- any gate (a stale approval, writes disabled, lost rights, a held instance): the run stops with the reason;
  the item stays pending, so a resume after fixing it sends it.
A finished run whose every item is done (none skipped) ends the publish stage.
"""

import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Connection, func, select, update

from app.api_errors import ApiError
from app.auth import Principal
from app.authz import policy
from app.authz.guard import member_roles
from app.db import tenant_session
from app.db_schema import breakdown_nodes, breakdown_publish_items, breakdown_publish_runs
from app.sync import queue
from app.sync.worker import JobContext, handler

log = logging.getLogger("inproom.breakdown.publish")
PUBLISH = "project.requirements.approve"
MAX_STEPS = 50  # items per job; the job enqueues itself again for the rest
MAX_WAITS = 5
BACKOFF_S = (30, 60, 120, 240, 480)
GATE_STOPS = {
    "APPROVAL_STALE",
    "WRITES_DISABLED",
    "APPROVAL_SCOPE_NOT_REQUIRED",
    "PROPOSAL_CHANGED",
    "PROPOSAL_REQUIRED",
    "FORBIDDEN",
    "PROCESS_ACTOR_NOT_ALLOWED",
    "TOOL_NOT_ON_STAGE",
    "PROCESS_NOT_ACTIVE",
    "PROCESS_STATE_CHANGED",
    "TOOL_TARGET_INVALID",
    "TOOL_SCOPE_DENIED",
}


def now() -> datetime:
    return datetime.now(UTC)


def publisher(conn: Connection, run: dict[str, Any]) -> Principal | None:
    """The run's publisher, if they may still publish: tenant roles from the start, project roles now."""
    principal = Principal(
        user_id=run["created_by"], tenant_id=run["tenant_id"], roles=frozenset(run["creator_roles"])
    )
    mine = member_roles(conn, run["tenant_id"], run["project_id"], run["created_by"])
    if not policy.decide(principal.roles, mine, PUBLISH).allowed:
        return None
    return principal


def _superseded(conn: Connection, run: dict[str, Any]) -> dict[str, Any] | None:
    """A newer review of the tree replaces the run's approval (INPROOM-328). The broker checks the rest of
    it for every item (version, hash, sources, expiry, the approvers' rights); the tree is locked."""
    from app.db_schema import breakdown_reviews

    r = breakdown_reviews.c
    tree = select(r.tree_id).where(r.id == run["review_id"]).scalar_subquery()
    newest = conn.execute(
        select(r.id).where(r.tree_id == tree).order_by(r.created_at.desc(), r.id.desc()).limit(1)
    ).scalar_one()
    if newest == run["review_id"]:
        return None
    return {"code": "APPROVAL_STALE", "message": "A newer review of the breakdown replaces this approval"}


def _lock(conn: Connection, run_id: Any) -> dict[str, Any] | None:
    pr = breakdown_publish_runs.c
    row = conn.execute(select(breakdown_publish_runs).where(pr.id == run_id).with_for_update()).mappings()
    found = row.first()
    return dict(found) if found else None


def _set_run(conn: Connection, run: dict[str, Any], **values: Any) -> None:
    pr = breakdown_publish_runs.c
    finished = values.get("status") in ("finished", "finished_with_failures", "stopped")
    conn.execute(
        update(breakdown_publish_runs)
        .where(pr.id == run["id"])
        .values(**values, version=pr.version + 1, updated_at=func.now())
        .values(**({"finished_at": func.now()} if finished else {}))
    )


def _set_item(conn: Connection, item: dict[str, Any], **values: Any) -> None:
    pi = breakdown_publish_items.c
    conn.execute(
        update(breakdown_publish_items).where(pi.id == item["id"]).values(**values, updated_at=func.now())
    )


def _event(conn: Connection, run: dict[str, Any], action: str, trace: str, payload: dict[str, Any]) -> None:
    from app import audit

    audit.record(
        conn,
        queue.system_principal(run["tenant_id"]),
        action,
        "breakdown_publish_run",
        str(run["id"]),
        trace_id=trace,
        payload=payload,
        project_id=run["project_id"],
    )


def _items(conn: Connection, run: dict[str, Any]) -> list[dict[str, Any]]:
    pi = breakdown_publish_items.c
    rows = conn.execute(
        select(breakdown_publish_items).where(pi.run_id == run["id"]).order_by(pi.position).with_for_update()
    ).mappings()
    return [dict(r) for r in rows]


def _next(conn: Connection, run: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """The next item to send, after carrying failures and skips down to children. Also the run's state."""
    items = _items(conn, run)
    by_ref = {i["ref"]: i for i in items}
    for i in items:  # in tree order, so a parent's state is final before its children are looked at
        parent = by_ref.get(i["parent_ref"]) if i["parent_ref"] else None
        if parent is None or i["state"] not in ("pending", "waiting"):
            continue
        if parent["state"] == "skipped":
            i["state"] = "skipped"
            _set_item(conn, i, state="skipped")
        elif parent["state"] in ("failed", "blocked"):
            reason = f"its parent {parent['ref']} was not published ({parent['code'] or parent['state']})"
            i |= {"state": "blocked", "code": "PARENT_FAILED", "reason": reason}
            _set_item(conn, i, state="blocked", code="PARENT_FAILED", reason=reason)
    t = now()
    held = any(i["state"] == "held" for i in items)
    # INPROOM-336: the run shares one Jira project's rate limit, so an item waiting for its Retry-After (or
    # for Jira to come back) pauses every other item too, until it is due
    cooling = any(i["state"] == "waiting" and i["retry_at"] and i["retry_at"] > t for i in items)
    for i in items if not held and not cooling else []:  # a held item holds the instance: nothing is sent
        parent = by_ref.get(i["parent_ref"]) if i["parent_ref"] else None
        ready = parent is None or parent["state"] == "done"
        due = i["state"] == "pending" or (i["state"] == "waiting" and i["retry_at"] and i["retry_at"] <= t)
        if ready and due:
            return i, {}
    waits = [i["retry_at"] for i in items if i["state"] == "waiting" and i["retry_at"]]
    return None, {
        "wait_until": min(waits) if waits and not held else None,
        "held": held,
        "failed": any(i["state"] in ("failed", "blocked") for i in items),
        "all_done": all(i["state"] == "done" for i in items),
    }


def _check_links(conn: Connection, run: dict[str, Any]) -> None:
    """INPROOM-339: the run ended, however it did: compare what it published with Jira."""
    from app.breakdown import links

    links.enqueue_all(conn, run["tenant_id"], run["project_id"])


def _finish(conn: Connection, job: dict[str, Any], run: dict[str, Any], state: dict[str, Any], trace: str):
    from app.processes import runtime

    if state["wait_until"] is not None:
        _set_run(conn, run, status="waiting")
        queue.enqueue(
            conn,
            run["tenant_id"],
            run["project_id"],
            "breakdown_publish",
            run["id"],
            "manual",
            run_after=state["wait_until"],
        )
        queue.finish(conn, job, {"waiting_until": state["wait_until"].isoformat()})
        return {"waiting_until": state["wait_until"].isoformat()}
    if state["held"]:
        _set_run(conn, run, status="held")
        _check_links(conn, run)
        queue.finish(conn, job, {"held": True})
        return {"held": True}
    status = "finished_with_failures" if state["failed"] else "finished"
    _set_run(conn, run, status=status, error=None)
    from app.modules.breakdown_publish import counts

    log.info(
        "breakdown.publish.finished",
        extra={"run": str(run["id"]), "status": status}
        | {f"n_{k}": v for k, v in counts(_items(conn, run)).items()},  # `created` is a LogRecord field
    )
    if state["all_done"]:  # every approved item is in Jira: the publish stage is done
        row = runtime.load(conn, run["project_id"], run["instance_id"], lock=True)
        if row["stage"] == "publish" and row["status"] == "active":
            principal = publisher(conn, run)
            if principal is not None:  # ended as the publisher: the stage is a person's (product owner)
                mine = member_roles(conn, run["tenant_id"], run["project_id"], run["created_by"])
                runtime.end_stage(conn, runtime.Actor(principal, mine, trace), row, "done", row["entry"])
    _event(conn, run, "breakdown.publish.finished", trace, {"status": status})
    _check_links(conn, run)
    queue.finish(conn, job, {"status": status})
    return {"status": status}


def _apply(conn: Connection, run: dict[str, Any], item: dict[str, Any], outcome: dict[str, Any], trace: str):
    """Record one item's outcome. Returns a run stop {code, message} when the run must stop."""
    if "result" in outcome:
        r = outcome["result"]
        _set_item(
            conn,
            item,
            state="done",
            jira_key=r.get("key"),
            link=r.get("link"),
            code=None,
            reason=None,
            details=None,
            retry_at=None,
            attempts=item["attempts"] + 1,
        )
        if item["node_id"] is not None:
            n = breakdown_nodes.c
            conn.execute(
                update(breakdown_nodes)
                .where(n.id == item["node_id"])
                .values(published_key=r.get("key"), published_at=func.now(), published_run_id=run["id"])
            )
        _event(
            conn,
            run,
            "breakdown.publish.item",
            trace,
            {
                "ref": item["ref"],
                "action": item["action"],
                "state": "done",
                "key": r.get("key"),
                "found_by_lookup": bool(r.get("found_by_lookup")),
            },
        )
        return None
    err: ApiError = outcome["error"]
    code, extra = err.code, err.extra
    if code == "TOOL_WRITE_FAILED":
        provider = extra.get("provider_code") or code
        _set_item(
            conn,
            item,
            state="failed",
            code=provider,
            reason=err.detail[:500],
            details=extra.get("details"),
            attempts=item["attempts"] + 1,
        )
        _event(
            conn,
            run,
            "breakdown.publish.item",
            trace,
            {"ref": item["ref"], "action": item["action"], "state": "failed", "code": provider},
        )
        return None
    if code in ("TOOL_PROVIDER_UNAVAILABLE", "TOOL_WRITE_IN_PROGRESS"):
        waits = item["attempts"] + 1
        if waits > MAX_WAITS:
            _set_item(
                conn,
                item,
                state="failed",
                code="JIRA_UNAVAILABLE",
                attempts=waits,
                reason=f"Jira did not take it after {MAX_WAITS} tries ({err.detail[:200]}): publish again",
            )
            return None
        after = extra.get("retry_after") or BACKOFF_S[min(waits, len(BACKOFF_S)) - 1]
        _set_item(
            conn,
            item,
            state="waiting",
            code=code,
            reason=err.detail[:500],
            attempts=waits,
            retry_at=now() + timedelta(seconds=int(after)),
        )
        return None
    if code == "PROCESS_EFFECT_UNKNOWN":
        _set_item(
            conn,
            item,
            state="held",
            code=code,
            attempts=item["attempts"] + 1,
            reason="Jira may or may not have it: a project admin checks Jira and settles it",
        )
        return None
    if code == "PARENT_NOT_PUBLISHED":
        _set_item(conn, item, state="blocked", code=code, reason=err.detail[:500])
        return None
    if code == "TOOL_PART_UNKNOWN":
        _set_item(conn, item, state="failed", code=code, reason=err.detail[:500])
        return None
    return {"code": code, "message": err.detail[:500]}  # a gate: stop, nothing more is sent


@handler("breakdown_publish")
def run_publish(ctx: JobContext) -> dict[str, Any]:
    from app.tools import broker

    job, trace = ctx.job, ctx.trace_id
    for _ in range(MAX_STEPS):
        with tenant_session(ctx.tenant) as conn:
            run = _lock(conn, job["source_id"])
            if run is None or run["status"] not in ("running", "waiting"):
                queue.finish(conn, job, {"skipped": run["status"] if run else "gone"})
                return {"skipped": run["status"] if run else "gone"}
            principal = publisher(conn, run)
            if principal is None:
                stop = {"code": "ACCESS_REVOKED", "message": "The publisher may no longer publish"}
                _set_run(conn, run, status="stopped", error=stop)
                _check_links(conn, run)
                _event(conn, run, "breakdown.publish.stopped", trace, stop)
                queue.finish(conn, job, stop)
                return stop
            if stop := _superseded(conn, run):
                _set_run(conn, run, status="stopped", error=stop)
                _check_links(conn, run)
                _event(conn, run, "breakdown.publish.stopped", trace, stop)
                queue.finish(conn, job, stop)
                return stop
            item, state = _next(conn, run)
            if item is None:
                return _finish(conn, job, run, state, trace)
            if run["status"] != "running":
                _set_run(conn, run, status="running")
            from app.processes import runtime

            entry = runtime.load(conn, run["project_id"], run["instance_id"])["entry"]
            queue.still_ours(conn, job)
        ref = {
            "entry": run["proposal_entry"],
            "version": run["proposal_version"],
            "sha256": run["proposal_sha256"],
        }
        started = time.monotonic()
        try:
            out = broker.write(
                broker.internal_request(trace),
                principal,
                run["project_id"],
                run["instance_id"],
                "jira.write",
                ref,
                {},
                entry,
                ctx.transports,
                part=item["ref"],
                permission=PUBLISH,
                attempt=item["send_round"],
            )
            outcome: dict[str, Any] = {"result": out["result"]}
        except ApiError as exc:
            outcome = {"error": exc}
        with tenant_session(ctx.tenant) as conn:
            run = _lock(conn, run["id"])
            assert run is not None
            item = next(i for i in _items(conn, run) if i["id"] == item["id"])
            stop = _apply(conn, run, item, outcome, trace)
            state_now = next(i for i in _items(conn, run) if i["id"] == item["id"])["state"]
            log.info(
                "breakdown.publish.item",
                extra={
                    "run": str(run["id"]),
                    "item": item["ref"],
                    "action": item["action"],
                    "outcome": state_now if stop is None else "stopped",
                    "code": outcome["error"].code if "error" in outcome else None,
                    "latency_ms": round((time.monotonic() - started) * 1000),
                },
            )
            if stop is not None:
                _set_run(conn, run, status="stopped", error=stop)
                _check_links(conn, run)
                _event(conn, run, "breakdown.publish.stopped", trace, stop)
                queue.finish(conn, job, stop)
                log.info("breakdown.publish.stopped", extra={"run": str(run["id"]), "code": stop["code"]})
                return stop
            queue.still_ours(conn, job)
    with tenant_session(ctx.tenant) as conn:  # more to do: the next job goes on
        queue.enqueue(conn, ctx.tenant, job["project_id"], "breakdown_publish", job["source_id"], "manual")
        queue.finish(conn, job, {"continued": True})
    return {"continued": True}
