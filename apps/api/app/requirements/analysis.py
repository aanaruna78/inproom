"""Analysing one exact draft revision (INPROOM-306 / story INPROOM-46, agreed 2026-12-13).

The evidence is the revision's typed paragraphs and the parsed sections of the document revisions it pins,
numbered in order. The model (`requirements.analyze@1`) proposes cited requirements and findings; anything it
does not cite is dropped and flagged `uncited`. The rule checks (`rules.py`) add what a reviewer must look at.
Each stored citation keeps where it points and a short quote, taken when the analysis ran; whether the reader
may still see it is decided when it is read.
"""

import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Connection, func, insert, select, update

from app.config import get_settings
from app.content import store as blobs
from app.content.derivatives import PRODUCERS
from app.db_schema import (
    derivatives,
    extracted_requirements,
    requirement_analyses,
    requirement_drafts,
    requirement_findings,
    requirement_revisions,
    source_objects,
    source_revisions,
)
from app.models import tasks
from app.requirements import rules

QUOTE = 300
SECTION_CHARS = 6000
ACTIVE = ("queued", "waiting", "running")


@dataclass
class Evidence:
    items: list[dict[str, Any]] = field(default_factory=list)  # {heading, text, anchor}
    pending: list[str] = field(default_factory=list)  # documents whose parse is not done yet
    findings: list[rules.Finding] = field(default_factory=list)  # failed parses, inaccessible documents
    documents: int = 0
    truncated: int = 0


def paragraphs(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", text or "") if p.strip()]


def _quote(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= QUOTE else text[: QUOTE - 1] + "…"


def revision_row(conn: Connection, draft_id: uuid.UUID, n: int) -> dict[str, Any]:
    v = requirement_revisions.c
    return dict(
        conn.execute(select(requirement_revisions).where(v.draft_id == draft_id, v.n == n)).mappings().one()
    )


def _pinned_revision(conn: Connection, project_id: uuid.UUID, pin: dict[str, Any]) -> dict[str, Any] | None:
    o, r = source_objects.c, source_revisions.c
    row = (
        conn.execute(
            select(
                o.status,
                o.status_reason,
                o.source_kind,
                o.source_id,
                o.project_id,
                o.external_id,
                o.title,
                o.current_revision_id,
                r.id,
                r.purged_at,
                r.content_sha256,
            )
            .select_from(source_objects.join(source_revisions, r.object_id == o.id))
            .where(
                o.project_id == project_id,
                o.source_kind == "upload",
                o.source_id == project_id,
                o.external_id == pin["document_id"],
                r.seq == pin["seq"],
            )
        )
        .mappings()
        .first()
    )
    return dict(row) if row else None


def parse_of(conn: Connection, revision_id: uuid.UUID) -> dict[str, Any] | None:
    v = derivatives.c
    row = (
        conn.execute(
            select(v.status, v.blob_key, v.error)
            .where(
                v.revision_id == revision_id,
                v.producer == "parse",
                v.producer_version == PRODUCERS["parse"].version,
                v.status.in_(("PENDING", "READY", "FAILED")),
            )
            .order_by(v.created_at.desc())
            .limit(1)
        )
        .mappings()
        .first()
    )
    return dict(row) if row else None


HIDDEN_BECAUSE = {
    "DELETED": "it was deleted",
    "PURGED": "its content was purged",
    "SOURCE_DISABLED": "uploads are not an allowed source in the project settings",
    "CLASSIFICATION_EXCEEDS_PROJECT": "its source is classified above the project's maximum classification",
}


def hidden_reason(conn: Connection, project_id: uuid.UUID, pin: dict[str, Any]) -> str | None:
    """Why the project may not see this pinned document revision now, or None (INPROOM-310). The one content
    rule (`access_reason`: item status, source status, the classification cap) plus the revision's purge."""
    from app.modules.content import access_reason

    found = _pinned_revision(conn, project_id, pin)
    if found is None:
        return "DELETED"
    denied = access_reason(conn, found)
    if denied is not None:
        return denied[0]
    return "PURGED" if found["purged_at"] is not None else None


def gather(conn: Connection, tenant: uuid.UUID, project: dict[str, Any], rev: dict[str, Any]) -> Evidence:
    """The numbered evidence of one revision. Pending parses are listed (the job waits for them); failed or
    inaccessible documents become findings, never evidence."""
    ev = Evidence(documents=len(rev["documents"]))
    for i, text in enumerate(paragraphs(rev["text"]), start=1):
        ev.items.append(
            {
                "heading": "Typed text",
                "text": text,
                "anchor": {"kind": "text", "revision": rev["n"], "paragraph": i, "quote": _quote(text)},
            }
        )
    for pin in rev["documents"]:
        name = pin["filename"]
        hidden = hidden_reason(conn, project["id"], pin)
        if hidden is not None:
            why = HIDDEN_BECAUSE.get(hidden, f"it is {hidden.lower().replace('_', ' ')}")
            ev.findings.append(
                rules.Finding("source_inaccessible", f"{name} (revision {pin['seq']}) cannot be read: {why}")
            )
            continue
        found = _pinned_revision(conn, project["id"], pin)
        assert found is not None  # not hidden
        parsed = parse_of(conn, found["id"])
        if parsed is None and found["current_revision_id"] != found["id"]:
            # INPROOM-311: replaced since it was pinned, and the old parse is gone: waiting would never end
            ev.findings.append(
                rules.Finding(
                    "source_inaccessible",
                    f"{name} (revision {pin['seq']}) was replaced; analyse again to use the new one",
                )
            )
            continue
        if parsed is None or parsed["status"] == "PENDING":
            ev.pending.append(pin["document_id"])
            continue
        if parsed["status"] == "FAILED":
            error = parsed["error"] or {}
            ev.findings.append(
                rules.Finding(
                    "parse_failed",
                    f"{name} (revision {pin['seq']}) could not be read "
                    f"({error.get('code') or 'PARSE_FAILED'}): "
                    f"{error.get('message') or 'no text was extracted'}. Fix or replace it",
                )
            )
            continue
        try:
            doc = json.loads(blobs.read(blobs.get_store(), parsed["blob_key"]))
        except (blobs.ObjectStoreUnavailable, blobs.BlobMissing, blobs.BlobCorrupt) as exc:
            ev.findings.append(
                rules.Finding(
                    "source_inaccessible", f"{name} (revision {pin['seq']}) is unavailable ({exc.code})"
                )
            )
            continue
        for s in doc.get("sections") or []:
            text = (s.get("text") or "").strip()
            if not text:
                continue
            heading = " > ".join(s.get("path") or []) or s.get("heading") or name
            ev.items.append(
                {
                    "heading": f"{name}: {heading}",
                    "text": text[:SECTION_CHARS],
                    "anchor": {
                        "kind": "section",
                        "document_id": pin["document_id"],
                        "seq": pin["seq"],
                        "sha256": pin["sha256"],
                        "filename": name,
                        "title": found["title"] or name,
                        "section": s.get("id"),
                        "anchor": s.get("anchor"),
                        "heading": s.get("heading"),
                        "page": s.get("page"),
                        "quote": _quote(text),
                    },
                }
            )
    if len(ev.items) > tasks.ANALYZE_MAX_ITEMS:
        ev.truncated = len(ev.items) - tasks.ANALYZE_MAX_ITEMS
        ev.items = ev.items[: tasks.ANALYZE_MAX_ITEMS]
        ev.findings.append(
            rules.Finding(
                "open_question",
                f"The draft has more than {tasks.ANALYZE_MAX_ITEMS} paragraphs and sections; the last "
                f"{ev.truncated} were not analysed. Split the draft",
            )
        )
    return ev


def batches(items: list[dict[str, Any]]) -> list[tuple[int, list[dict[str, Any]]]]:
    """(offset, items) per model call."""
    size = tasks.ANALYZE_BATCH
    return [(i, items[i : i + size]) for i in range(0, len(items), size)]


def accept(
    out: Any, offset: int, items: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[rules.Finding]]:
    """The model's answer for one batch as stored rows: cites become anchors; uncited output is dropped and
    reported as `uncited`."""
    reqs: list[dict[str, Any]] = []
    findings: list[rules.Finding] = []

    def anchors(cites: list[int]) -> list[dict[str, Any]]:
        out, seen = [], set()
        for n in cites:
            i = offset + n - 1
            if 0 <= i < len(items) and i not in seen:
                seen.add(i)
                out.append(items[i]["anchor"])
        return out

    for r in out.requirements:
        cited = anchors(r.cites)
        if not cited:
            findings.append(
                rules.Finding(
                    "uncited",
                    f"The analysis proposed “{_quote(r.text)}” without citing the draft; it was not kept. "
                    "Add it by hand if it is meant",
                )
            )
            continue
        reqs.append({"kind": r.kind, "text": r.text.strip(), "confidence": r.confidence, "anchors": cited})
    for f in out.findings:
        cited = anchors(f.cites)
        if not cited:
            findings.append(
                rules.Finding(
                    "uncited", f"An uncited {f.kind.replace('_', ' ')} was not kept: {_quote(f.detail)}"
                )
            )
            continue
        findings.append(rules.Finding(f.kind, f.detail.strip(), cited))
    return reqs, findings


def store(
    conn: Connection,
    analysis: dict[str, Any],
    reqs: list[dict[str, Any]],
    found: list[rules.Finding],
    typed_text: str,
    documents: int,
) -> tuple[int, int]:
    """Number the requirements, run the rule checks and insert everything. Returns the two counts."""
    for n, r in enumerate(reqs, start=1):
        r["n"] = n
    headings = {r["n"]: [a.get("heading") or "" for a in r["anchors"]] for r in reqs}
    found = found + rules.check(reqs, typed_text=typed_text, documents=documents, headings=headings)
    base = {
        "tenant_id": analysis["tenant_id"],
        "analysis_id": analysis["id"],
        "draft_id": analysis["draft_id"],
    }
    if reqs:
        conn.execute(
            insert(extracted_requirements),
            [
                base
                | {
                    "n": r["n"],
                    "kind": r["kind"],
                    "text": r["text"][:4000],
                    "original_text": r["text"][:4000],
                    "confidence": r["confidence"],
                    "source": "model",
                    "anchors": r["anchors"],
                }
                for r in reqs
            ],
        )
    if found:
        conn.execute(
            insert(requirement_findings),
            [
                base
                | {
                    "n": n,
                    "kind": f.kind,
                    "detail": f.detail[:4000],
                    "anchors": f.anchors,
                    "requirements": f.requirements,
                }
                for n, f in enumerate(found, start=1)
            ],
        )
    return len(reqs), len(found)


# ---------------------------------------------------------------- reading


def stale(conn: Connection, analysis: dict[str, Any], draft: dict[str, Any]) -> bool:
    """True when the draft moved on or a pinned document has a newer revision than the one analysed."""
    if analysis["revision"] != draft["revision"]:
        return True
    rev = revision_row(conn, draft["id"], analysis["revision"])
    o, r = source_objects.c, source_revisions.c
    for pin in rev["documents"]:
        current = conn.execute(
            select(r.seq)
            .select_from(source_objects.join(source_revisions, r.id == o.current_revision_id))
            .where(
                o.project_id == draft["project_id"],
                o.source_kind == "upload",
                o.source_id == draft["project_id"],
                o.external_id == pin["document_id"],
            )
        ).scalar()
        if current is not None and current != pin["seq"]:
            return True
    return False


def latest(conn: Connection, draft_id: uuid.UUID) -> dict[str, Any] | None:
    a = requirement_analyses.c
    row = (
        conn.execute(
            select(requirement_analyses)
            .where(a.draft_id == draft_id)
            .order_by(a.created_at.desc(), a.id.desc())
            .limit(1)
        )
        .mappings()
        .first()
    )
    return dict(row) if row else None


def counts(conn: Connection, analysis_id: uuid.UUID) -> dict[str, int]:
    e, f = extracted_requirements.c, requirement_findings.c
    reviews = dict(
        conn.execute(
            select(e.review, func.count()).where(e.analysis_id == analysis_id).group_by(e.review)
        ).all()
    )
    open_findings = conn.execute(
        select(func.count()).where(f.analysis_id == analysis_id, f.resolved.is_(False))
    ).scalar()
    return {
        "requirements": sum(reviews.values()),
        "unreviewed": reviews.get("proposed", 0),
        "rejected": reviews.get("rejected", 0),
        "open_findings": open_findings or 0,
    }


def latest_summary(conn: Connection, draft: dict[str, Any]) -> dict[str, Any] | None:
    a = latest(conn, draft["id"])
    if a is None:
        return None
    return {
        "id": str(a["id"]),
        "revision": a["revision"],
        "status": a["status"],
        "stale": stale(conn, a, draft),
        "error": a["error"],
        "created_at": a["created_at"].isoformat(),
        "finished_at": a["finished_at"].isoformat() if a["finished_at"] else None,
    } | (counts(conn, a["id"]) if a["status"] == "succeeded" else {})


class Visibility:
    """Whether the reader may see each cited document now, by the same rule as every other content read
    (`hidden_reason`): deleted, purged, excluded, uploads not allowed, or classified above the cap."""

    def __init__(self, conn: Connection, tenant: uuid.UUID, project: dict[str, Any]):
        self.conn, self.project = conn, project
        self.cache: dict[tuple[str, int], str | None] = {}

    def why_not(self, anchor: dict[str, Any]) -> str | None:
        if anchor.get("kind") != "section":
            return None
        key = (anchor["document_id"], anchor["seq"])
        if key not in self.cache:
            self.cache[key] = hidden_reason(self.conn, self.project["id"], anchor)
        return self.cache[key]

    def show(self, anchors: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
        out, withheld = [], False
        for a in anchors:
            reason = self.why_not(a)
            if reason:
                withheld = True
                out.append({"kind": a.get("kind"), "withheld": True, "reason": reason})
            else:
                out.append(a | {"withheld": False})
        return out, withheld


def canonical_sha256(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def mark_draft_analyzed(conn: Connection, analysis: dict[str, Any]) -> None:
    d = requirement_drafts.c
    conn.execute(
        update(requirement_drafts)
        .where(d.id == analysis["draft_id"], d.revision == analysis["revision"], d.status == "draft")
        .values(status="analyzed")
    )


def parse_wait_seconds() -> int:
    return get_settings().requirements_parse_wait_seconds
