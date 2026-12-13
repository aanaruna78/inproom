"""Evidence for tool writes (INPROOM-299): the broker's steps, as ledger rows. Every function appends inside
the caller's transaction, so a row commits exactly with the step it records."""

from typing import Any

from sqlalchemy import Connection, select

from app.db_schema import model_calls, process_effects
from app.evidence import ledger
from app.processes import runtime


def person(actor: runtime.Actor) -> dict[str, Any]:
    return {
        "kind": "person",
        "user": actor.user_id,
        "tenant_roles": sorted(actor.principal.roles),
        "project_roles": sorted(actor.member_roles),
    }


def system(reason: str) -> dict[str, Any]:
    return {"kind": "system", "reason": reason}


def agent(conn: Connection, actor: runtime.Actor, row: dict[str, Any]) -> dict[str, Any]:
    """An agent step, for its starter. Its model call is the step's latest model effect at this entry."""
    s = runtime.definition_of(conn, row).stage(row["stage"])
    f = process_effects.c
    result = conn.execute(
        select(f.result)
        .where(f.instance_id == row["id"], f.entry == row["entry"], f.tool.is_(None), f.status == "succeeded")
        .order_by(f.finished_at.desc().nulls_last())
        .limit(1)
    ).scalar()
    model = None
    if result and result.get("call_id"):
        m = model_calls.c
        found = (
            conn.execute(
                select(m.call_id, m.prompt_version, m.model_name, m.task)
                .where(m.call_id == result["call_id"])
                .order_by(m.attempt.desc())
                .limit(1)
            )
            .mappings()
            .first()
        )
        if found:
            model = {
                "call_id": str(found["call_id"]),
                "task": found["task"],
                "prompt_version": found["prompt_version"],
                "model": found["model_name"],
            }
    return {
        "kind": "agent",
        "stage": row["stage"],
        "task": s.agent.task if s is not None and s.agent else None,
        "on_behalf_of": actor.user_id,
        "model_call": model,
    }


def _append(conn: Connection, row: dict[str, Any], key: str, kind: str, actor: dict, payload: dict) -> None:
    ledger.append(
        conn,
        tenant_id=row["tenant_id"],
        project_id=row["project_id"],
        instance_id=row["id"],
        chain=key,
        kind=kind,
        actor=actor,
        payload=payload,
    )


def started(
    conn: Connection,
    row: dict[str, Any],
    key: str,
    who: dict[str, Any],
    p: dict[str, Any],
    approval: dict[str, Any],
    send: dict[str, Any],
) -> None:
    """Before a send: the proposal and the approval as used (once per chain), then this send."""
    if not ledger.chain(conn, row["project_id"], key):
        _append(
            conn,
            row,
            key,
            "proposal",
            {"kind": "person", "user": p["proposer"]},
            {
                "entry": p["entry"],
                "version": p["version"],
                "sha256": p["sha256"],
                "process_version": p["process_version"],
                "summary": p["summary"],
                "sources": p["sources"],
                "proposed_at": p["at"].isoformat(),
            },
        )
        _append(conn, row, key, "approval", who, approval)
    _append(conn, row, key, "sent", who, send)


def result(conn: Connection, row: dict[str, Any], key: str, who: dict[str, Any], outcome: dict) -> None:
    payload = {"outcome": outcome["status"]}
    if "result" in outcome:
        payload["after"] = outcome["result"]
    if outcome.get("error"):
        payload["error"] = outcome["error"]
    _append(conn, row, key, "result", who, payload)


def settled(conn: Connection, row: dict[str, Any], key: str, who: dict, decision: str, reason: str) -> None:
    _append(conn, row, key, "settled", who, {"decision": decision, "reason": reason[:500]})
