"""What a reader sees of a stored readiness result (INPROOM-357 / story INPROOM-52, agreed 2026-12-28).

- **Hidden at read time:** a finding that cites an issue now withheld by its security level or gone from the
  source, or a document the project may no longer serve, is not shown: it is counted (`hidden.findings`). So
  are dependencies on such issues (`hidden.dependencies`), and a cycle names only the issues still visible.
  The stored status is kept: a hidden finding still counts, and the reader is told to check in Jira.
- **Stale:** the story's current record revision is not the one the run read, or a cited document's current
  revision is not the one it cited (or the document is gone).
- **Override:** a product owner or admin marked the story ready for one record revision, with a reason. It
  lapses as soon as the story's current revision differs; the computed status then applies again.
"""

import uuid
from typing import Any

from sqlalchemy import Connection, select, tuple_

from app.content.visibility import visible
from app.db_schema import jira_issue_facts, readiness_overrides, source_objects
from app.readiness import run as rr


def facts(conn: Connection, source_id: uuid.UUID) -> tuple[set[str], set[str]]:
    """(issue ids, keys) of the source's issues a reader may see now."""
    f = jira_issue_facts.c
    rows = conn.execute(select(f.issue_id, f.key).where(f.source_id == source_id, f.withheld.is_(False)))
    ids, keys = set(), set()
    for row in rows:
        ids.add(row.issue_id)
        if row.key:
            keys.add(row.key)
    return ids, keys


def documents(conn: Connection, project_id: uuid.UUID, findings: list[dict]) -> dict[str, str]:
    """object id -> current revision id of the cited documents the project may serve now."""
    ids = {
        c["object_id"]
        for f in findings
        for c in f["citations"]
        if c.get("type") == "document" and c.get("object_id")
    }
    o = source_objects.c
    if not ids:
        return {}
    rows = conn.execute(
        select(o.id, o.current_revision_id).where(
            o.id.in_([uuid.UUID(i) for i in ids]), visible(conn, project_id)
        )
    )
    return {str(r.id): str(r.current_revision_id) for r in rows}


def _document_shown(c: dict[str, Any], docs: dict[str, str]) -> bool:
    if c.get("object_id"):
        return c["object_id"] in docs
    return True  # cited before revisions were pinned: shown, and read as changed


def shown(findings: list[dict], keys: set[str], docs: dict[str, str]) -> tuple[list[dict], int]:
    """(the findings the reader may see, how many are hidden)."""
    out, hidden = [], 0
    for f in findings:
        ok = all(
            (c.get("type") != "issue" or c.get("key") in keys)
            and (c.get("type") != "document" or _document_shown(c, docs))
            for c in f["citations"]
        )
        if ok:
            out.append(f)
        else:
            hidden += 1
    return out, hidden


def dependencies(deps: dict[str, Any], ids: set[str], keys: set[str]) -> tuple[dict[str, Any], int]:
    """The dependencies without issues the reader can no longer see, and how many were removed."""
    deps = dict(deps or {})
    removed = 0
    for name, test in (
        ("blockers", lambda e: e.get("issue_id") in ids),
        ("blocking", lambda e: e.get("issue_id") in ids),
        ("related", lambda e: e.get("key") in keys),
    ):
        entries = deps.get(name) or []
        kept = [e for e in entries if test(e)]
        removed += len(entries) - len(kept)
        deps[name] = kept
    if deps.get("parent_key") and deps["parent_key"] not in keys:
        deps["parent_key"] = None
        removed += 1
    cycle = deps.get("cycle")
    if cycle:
        kept = [k for k in cycle.get("keys", []) if k in keys]
        gone = len(cycle.get("keys", [])) - len(kept)
        deps["cycle"] = {"keys": kept, "hidden": cycle.get("hidden", 0) + gone}
    return deps, removed


def stale(
    result: dict[str, Any], current_sha: str | None, findings: list[dict], docs: dict[str, str]
) -> dict[str, Any]:
    """Whether the story or a cited document changed since the run read them."""
    story = result["revision_sha256"] is not None and current_sha != result["revision_sha256"]
    changed = set()
    for f in findings:
        for c in f["citations"]:
            if c.get("type") != "document":
                continue
            if not c.get("object_id") or docs.get(c["object_id"]) != c.get("revision_id"):
                changed.add((c.get("object_id"), c.get("source_id"), c.get("external_id")))
    return {"story": story, "documents": len(changed), "any": story or bool(changed)}


def current(conn: Connection, project_id: uuid.UUID, source_id: uuid.UUID, issues: list[dict]) -> dict:
    """issue id -> its current record revision sha256 (None when not stored)."""
    return {p["issue_id"]: p["sha256"] for p in rr.pin(conn, project_id, source_id, issues)}


def overrides(conn: Connection, source_id: uuid.UUID, issue_ids: list[str]) -> dict[str, dict[str, Any]]:
    """issue id -> its override in force (not withdrawn; it may have lapsed)."""
    if not issue_ids:
        return {}
    v = readiness_overrides.c
    rows = conn.execute(
        select(readiness_overrides).where(
            tuple_(v.source_id, v.issue_id).in_([(source_id, i) for i in issue_ids]), v.withdrawn_at.is_(None)
        )
    ).mappings()
    return {r["issue_id"]: dict(r) for r in rows}


def effective(status: str, override: dict[str, Any] | None, current_sha: str | None) -> tuple[str, bool]:
    """(the status shown, whether the override lapsed)."""
    if override is None:
        return status, False
    if current_sha is None or override["revision_sha256"] != current_sha:
        return status, True
    return "ready", False
