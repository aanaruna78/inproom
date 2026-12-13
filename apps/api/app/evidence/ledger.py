"""The evidence ledger (INPROOM-299 / story INPROOM-45, agreed 2026-12-13).

One append-only chain per external mutation; today a tool write, whose chain is its effect key
(`write:<proposal id>:<tool>`). Each step appends one row in the step's own transaction:

    proposal -> approval -> sent -> result [-> settled] [-> sent -> result ...]

A row's `sha256` covers canonical JSON of {chain, seq, kind, actor, payload, prev_sha256, recorded_at}, and
its `prev_sha256` is the previous row's `sha256` (64 zeros for the first), so an altered, missing, extra or
reordered row is detectable. Actor and payload are hashed as PostgreSQL stores them (JSONB rewrites some
numbers, INPROOM-288). Rows are scrubbed (`redact.scrub`) before they are hashed and stored.
"""

import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Connection, insert, select

from app.db_schema import evidence_records
from app.evidence import redact

GENESIS = "0" * 64
KINDS = ("proposal", "approval", "sent", "result", "settled")
OPEN = ("started", "unknown", "not_sent")  # effect statuses of a write that is not finished


class EvidenceWriteFailed(Exception):
    """The ledger could not be written: the step rolls back and nothing is sent."""


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="microseconds")


def row_hash(r: dict[str, Any]) -> str:
    content = {
        "chain": r["chain"],
        "seq": r["seq"],
        "kind": r["kind"],
        "actor": r["actor"],
        "payload": r["payload"],
        "prev_sha256": r["prev_sha256"],
        "recorded_at": _stamp(r["recorded_at"]),
    }
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def append(
    conn: Connection,
    *,
    tenant_id: uuid.UUID,
    project_id: uuid.UUID,
    instance_id: uuid.UUID,
    chain: str,
    kind: str,
    actor: dict[str, Any],
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Append one step to `chain` inside the caller's transaction. Raises EvidenceWriteFailed."""
    from app.processes.proposals import as_stored

    assert kind in KINDS, kind
    e = evidence_records.c
    try:
        last = (
            conn.execute(
                select(e.seq, e.sha256)
                .where(e.tenant_id == tenant_id, e.chain == chain)
                .order_by(e.seq.desc())
                .limit(1)
            )  # no row lock (the role may not update): callers hold the instance lock, and uq (chain, seq)
            .mappings()
            .first()
        )
        row = {
            "tenant_id": tenant_id,
            "project_id": project_id,
            "instance_id": instance_id,
            "chain": chain,
            "seq": (last["seq"] + 1) if last else 1,
            "kind": kind,
            "actor": as_stored(conn, redact.scrub(actor)),
            "payload": as_stored(conn, redact.scrub(payload)),
            "prev_sha256": last["sha256"] if last else GENESIS,
            "recorded_at": datetime.now(UTC),
        }
        row["sha256"] = row_hash(row)
        conn.execute(insert(evidence_records).values(**row))
    except Exception as exc:  # noqa: BLE001 - any failure here must stop the step
        raise EvidenceWriteFailed(f"{type(exc).__name__}: {str(exc)[:200]}") from exc
    return row


def chain(conn: Connection, project_id: uuid.UUID, key: str) -> list[dict[str, Any]]:
    e = evidence_records.c
    stmt = (
        select(evidence_records)
        .where(e.project_id == project_id, e.chain == key)
        .order_by(e.seq, e.recorded_at, e.id)
    )
    return [dict(r) for r in conn.execute(stmt).mappings()]


# What may follow each step (None: the first row).
_NEXT: dict[str | None, tuple[str, ...]] = {
    None: ("proposal",),
    "proposal": ("approval",),
    "approval": ("sent",),
    "sent": ("result",),
    "result": ("sent", "settled"),
    "settled": ("sent",),
}


def _receipts(payload: dict[str, Any], effect: dict[str, Any]) -> list[str]:
    """The last result's receipt and error against the effect ledger's (INPROOM-302). Both were scrubbed with
    the same idempotent scrub, so equal values compare equal. Skipped when the caller did not load them."""
    out = []
    if "result" in effect and (payload.get("after") or None) != (effect["result"] or None):
        out.append("mismatch: the last result's receipt differs from the effect ledger's result")
    if "error" in effect and (payload.get("error") or None) != (effect["error"] or None):
        out.append("mismatch: the last result's error differs from the effect ledger's error")
    return out


def _settlement(payload: dict[str, Any], effect: dict[str, Any]) -> list[str]:
    """A settlement leaves the write `settled` (to send again) or `failed` with SETTLED_AS_FAILED."""
    decision = payload.get("decision")
    expected = {"send_again": "settled", "fail": "failed"}.get(decision)
    if effect["status"] != expected:
        return [f"mismatch: settled as {decision}, the effect ledger says {effect['status']}"]
    if (
        decision == "fail"
        and "error" in effect
        and (effect["error"] or {}).get("code") != "SETTLED_AS_FAILED"
    ):
        return ["mismatch: settled as fail, but the effect ledger's error is not SETTLED_AS_FAILED"]
    return []


def integrity(rows: list[dict[str, Any]], effect: dict[str, Any] | None) -> dict[str, Any]:
    """Recompute every hash and check the steps against the effect ledger. Problems are listed, not hidden."""
    problems: list[str] = []
    prev_hash, prev_kind = GENESIS, None
    for i, r in enumerate(rows, start=1):
        if r["seq"] != i:
            problems.append(f"row {r['seq']}: expected sequence {i} (a row is missing or extra)")
        if row_hash(r) != r["sha256"]:
            problems.append(f"row {r['seq']}: altered (its hash does not match its content)")
        if r["prev_sha256"] != prev_hash:
            problems.append(f"row {r['seq']}: broken link (it does not follow row {i - 1})")
        if r["kind"] not in _NEXT.get(prev_kind, ()):
            problems.append(f"row {r['seq']}: {r['kind']} cannot follow {prev_kind or 'the start'}")
        prev_hash, prev_kind = r["sha256"], r["kind"]
    if rows and effect is None:
        problems.append("no write in the effect ledger matches this chain")
    if effect is not None:
        results = [r for r in rows if r["kind"] == "result"]
        if not rows:
            problems.append("the write has no evidence")
        elif prev_kind == "sent" and effect["status"] != "started":
            problems.append(
                f"missing result: the last send has no result, and the write is {effect['status']}"
            )
        elif results and prev_kind == "result":
            last = results[-1]["payload"].get("outcome")
            if last != effect["status"]:
                problems.append(
                    f"mismatch: the last result is {last}, the effect ledger says {effect['status']}"
                )
            problems += _receipts(results[-1]["payload"], effect)
        elif prev_kind == "settled":
            problems += _settlement(rows[-1]["payload"], effect)
        sends = sum(1 for r in rows if r["kind"] == "sent")
        if rows and sends != effect["sends"]:
            problems.append(f"mismatch: {sends} sent rows, the effect ledger counts {effect['sends']} sends")
    return {"ok": not problems, "problems": problems}
