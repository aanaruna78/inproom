"""Proposals: what an approval stage approves (INPROOM-285 / story INPROOM-43).

In an approval stage, the proposer (the person who ended the previous stage) or a project admin submits a
proposal: a summary, a JSON body (the draft or diff), an optional target, and the source objects it was based
on. Each source is pinned to its current revision. A version is never changed: revising adds the next version
of that stage entry, and the same content as the latest version is a replay, not a new version.

Each version carries the SHA-256 of its canonical content (summary, body, target and pinned sources, with keys
and sources in a stable order). Votes name a version and this hash (INPROOM-286), and the hash is recomputed
whenever an approval is used.

The hash covers the body and target as PostgreSQL stores and returns them (JSONB rewrites numbers such as
1e20), so a stored row always hashes to its record (INPROOM-288). Content PostgreSQL cannot store (a NUL
character, a non-finite number) is refused with its path before anything is written (INPROOM-290).

The caller holds the instance row lock (`runtime.load(..., lock=True)`), so versions are consecutive.
"""

import hashlib
import json
import math
import uuid
from typing import Any

from sqlalchemy import Connection, bindparam, func, insert, select, text
from sqlalchemy.dialects.postgresql import JSONB

from app import audit
from app.api_errors import ApiError, conflict
from app.authz import policy
from app.content.visibility import visible
from app.db_schema import process_proposals, source_objects, source_revisions
from app.processes import runtime

MAX_BODY_BYTES = 256 * 1024
MAX_SOURCES = 100


def canonical(summary: str, body: Any, target: Any, sources: list[dict[str, str]]) -> bytes:
    """The bytes the hash covers. Sources are ordered by object id; JSON keys are sorted."""
    pinned = sorted(
        ({"object_id": s["object_id"], "revision_id": s["revision_id"]} for s in sources),
        key=lambda s: (s["object_id"], s["revision_id"]),
    )
    content = {"summary": summary, "body": body, "target": target, "sources": pinned}
    return json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def digest(summary: str, body: Any, target: Any, sources: list[dict[str, str]]) -> str:
    return hashlib.sha256(canonical(summary, body, target, sources)).hexdigest()


def intact(p: dict[str, Any]) -> bool:
    """The stored row still hashes to its recorded SHA-256."""
    return digest(p["summary"], p["body"], p["target"], p["sources"]) == p["sha256"]


def versions(conn: Connection, row: dict[str, Any], entry: int | None = None) -> list[dict[str, Any]]:
    """Every version of a stage entry (the current one by default), oldest first."""
    q = process_proposals.c
    stmt = (
        select(process_proposals)
        .where(q.instance_id == row["id"], q.entry == (entry or row["entry"]))
        .order_by(q.version)
    )
    return [dict(r) for r in conn.execute(stmt).mappings()]


def latest(conn: Connection, row: dict[str, Any], entry: int | None = None) -> dict[str, Any] | None:
    """The newest version of a stage entry (the current one by default)."""
    q = process_proposals.c
    stmt = (
        select(process_proposals)
        .where(q.instance_id == row["id"], q.entry == (entry or row["entry"]))
        .order_by(q.version.desc())
        .limit(1)
    )
    found = conn.execute(stmt).mappings().first()
    return dict(found) if found else None


def get(conn: Connection, row: dict[str, Any], version: int, entry: int | None = None) -> dict[str, Any]:
    """One version of a stage entry (the current one by default)."""
    q = process_proposals.c
    entry = entry or row["entry"]
    stmt = select(process_proposals).where(q.instance_id == row["id"], q.entry == entry, q.version == version)
    found = conn.execute(stmt).mappings().first()
    if found is None:
        raise ApiError(
            404, "PROPOSAL_NOT_FOUND", "Proposal not found", f"No version {version} at stage entry {entry}"
        )
    return dict(found)


def unstorable(value: Any, path: str) -> list[dict[str, str]]:
    """Where `value` holds what PostgreSQL cannot store: a NUL character in a string or key, or a number that
    is not finite (JSON's 1e400 reads as infinity)."""
    if isinstance(value, str):
        return [{"path": path, "message": "must not contain the NUL character"}] if "\x00" in value else []
    if isinstance(value, float) and not math.isfinite(value):
        return [{"path": path, "message": "must be a finite number"}]
    errors: list[dict[str, str]] = []
    if isinstance(value, dict):
        for k, v in value.items():
            if "\x00" in str(k):
                errors.append({"path": path, "message": "keys must not contain the NUL character"})
            errors += unstorable(v, f"{path}.{k}")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            errors += unstorable(v, f"{path}[{i}]")
    return errors


_AS_STORED = text("SELECT CAST(:v AS jsonb)").bindparams(bindparam("v", type_=JSONB))


def as_stored(conn: Connection, value: Any) -> Any:
    """`value` exactly as a JSONB column stores and returns it."""
    return None if value is None else conn.execute(_AS_STORED, {"v": value}).scalar_one()


def may_propose(actor: runtime.Actor, row: dict[str, Any]) -> bool:
    """The proposer of this stage entry or a project admin; a read-only caller never."""
    if policy.read_only(actor.principal.roles):
        return False
    if policy.PROJECT_ADMIN in actor.roles:
        return True
    return row["proposer"] is not None and row["proposer"] == actor.user_id


def _invalid(errors: list[dict[str, str]]) -> ApiError:
    return ApiError(
        422,
        "PROPOSAL_INVALID",
        "The proposal cannot be accepted",
        "; ".join(f"{e['path']}: {e['message']}" for e in errors)[:500],
        errors=errors,
    )


def pin(conn: Connection, project_id: uuid.UUID, source_ids: list[uuid.UUID]) -> list[dict[str, str]]:
    """Each source object, visible to the project now, at its current revision. Errors name their paths."""
    if len(source_ids) > MAX_SOURCES:
        raise _invalid([{"path": "sources", "message": f"at most {MAX_SOURCES} sources"}])
    o = source_objects.c
    wanted = list(dict.fromkeys(source_ids))
    found = {
        r.id: r.current_revision_id
        for r in conn.execute(
            select(o.id, o.current_revision_id).where(o.id.in_(wanted), visible(conn, project_id))
        )
    }
    errors = [
        {"path": f"sources[{i}]", "message": "unknown, or not visible to this project"}
        for i, sid in enumerate(source_ids)
        if found.get(sid) is None
    ]
    if errors:
        raise _invalid(errors)
    return [{"object_id": str(sid), "revision_id": str(found[sid])} for sid in wanted]


def pin_at(
    conn: Connection, project_id: uuid.UUID, pins: list[tuple[uuid.UUID, uuid.UUID]]
) -> list[dict[str, str]]:
    """Each (source object, revision) as given: the revision the content was written from, which may be older
    than the current one, so the approval checks see it changed (INPROOM-329). The object must be visible to
    the project now and the revision its own. Errors name their paths."""
    if len(pins) > MAX_SOURCES:
        raise _invalid([{"path": "sources", "message": f"at most {MAX_SOURCES} sources"}])
    o, r = source_objects.c, source_revisions.c
    wanted = list(dict.fromkeys(pins))
    found = {
        (row.object_id, row.revision_id)
        for row in conn.execute(
            select(o.id.label("object_id"), r.id.label("revision_id"))
            .select_from(source_objects.join(source_revisions, r.object_id == o.id))
            .where(r.id.in_([rid for _, rid in wanted]), visible(conn, project_id))
        )
    }
    errors = [
        {"path": f"sources[{i}]", "message": "unknown, another object's revision, or not visible here"}
        for i, pair in enumerate(wanted)
        if pair not in found
    ]
    if errors:
        raise _invalid(errors)
    return [{"object_id": str(oid), "revision_id": str(rid)} for oid, rid in wanted]


def submit(
    conn: Connection,
    actor: runtime.Actor,
    row: dict[str, Any],
    *,
    summary: str,
    body: Any,
    target: dict[str, Any] | None,
    source_ids: list[uuid.UUID],
    expected_entry: int,
    revisions: list[tuple[uuid.UUID, uuid.UUID]] | None = None,
) -> tuple[dict[str, Any], bool]:
    """The next version, or the latest one if its content is the same. Returns (proposal, created). Sources
    are pinned at their current revision, or at exactly the (object, revision) pairs in `revisions`."""
    runtime._expect(row, expected_entry)
    s = runtime.definition_of(conn, row).stage(row["stage"])
    if s is None or s.kind != "approval":
        raise conflict(
            "PROCESS_OUTCOME_INVALID", f"{row['stage']} is not an approval stage: it takes no proposals"
        )
    if not may_propose(actor, row):
        reason = "only the proposer of this stage or a project admin submits proposals"
        audit.record_denied(
            actor.principal,
            "process.propose",
            "process_instance",
            str(row["id"]),
            trace_id=actor.trace_id,
            reason=reason,
            project_id=row["project_id"],
        )
        raise ApiError(403, "PROPOSAL_NOT_ALLOWED", "Forbidden", reason)
    if errors := unstorable(summary, "summary") + unstorable(body, "body") + unstorable(target, "target"):
        raise _invalid(errors[:20])
    body, target = as_stored(conn, body), as_stored(conn, target)
    if len(json.dumps(body, ensure_ascii=False).encode()) > MAX_BODY_BYTES:
        raise _invalid([{"path": "body", "message": f"at most {MAX_BODY_BYTES} bytes as JSON"}])
    sources = (
        pin(conn, row["project_id"], source_ids)
        if revisions is None
        else pin_at(conn, row["project_id"], revisions)
    )
    sha = digest(summary, body, target, sources)
    last = latest(conn, row)
    if last is not None and last["sha256"] == sha:
        return last, False
    version = (last["version"] if last else 0) + 1
    created = (
        conn.execute(
            insert(process_proposals)
            .values(
                tenant_id=row["tenant_id"],
                instance_id=row["id"],
                entry=row["entry"],
                stage=row["stage"],
                process_version=row["process_version"],
                version=version,
                summary=summary,
                body=body,
                target=target,
                sources=sources,
                sha256=sha,
                proposer=actor.user_id,
                # after the locks: in order with decisions a waiting submit came after (INPROOM-340)
                at=func.clock_timestamp(),
            )
            .returning(process_proposals)
        )
        .mappings()
        .one()
    )
    runtime._record(conn, actor, "process.proposed", row, version=version, sha256=sha, sources=len(sources))
    return dict(created), True
