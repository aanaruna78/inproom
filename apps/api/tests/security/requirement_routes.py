"""Shared by the role matrix and the tenant-isolation suite: request bodies for the requirement routes
(INPROOM-305, INPROOM-306), and a world's succeeded analysis."""

import uuid

from sqlalchemy import insert, select

from app.db import tenant_session
from app.db_schema import (
    extracted_requirements,
    requirement_analyses,
    requirement_baselines,
    requirement_drafts,
    requirement_findings,
)

DRAFT_DOCUMENT = ("draft.md", b"# Draft document")  # PUT re-sends these bytes: same seq, repeatable


def requirements_body(method: str, path: str) -> dict | None:
    if "/requirements" not in path:
        return None
    if method == "POST" and path.endswith("/requirements"):
        return {"json": {"title": "Matrix draft"}}
    if method == "PATCH" and "/items/" in path:
        return {"json": {"review": "confirmed"}}  # already confirmed: repeatable
    if method == "PATCH" and "/findings/" in path:
        return {"json": {"resolved": False}}
    if method == "PATCH":
        return {"json": {"title": "World draft"}}  # unchanged: repeatable for every actor
    if method == "POST" and path.endswith("/analyses"):
        return {"json": {"revision": 1}}  # replaced by the caller where it matters
    if method == "POST" and path.endswith("/items"):
        return {"json": {"text": "Matrix requirement", "kind": "functional"}}
    if method == "POST" and path.endswith("/notes"):
        return {"json": {"text": "Matrix note"}}
    if method == "POST" and path.endswith("/documents"):
        return {"files": {"files": ("matrix.md", b"# Matrix requirement")}}
    if method == "POST" and path.endswith("/link"):
        return {"json": {"document_id": str(uuid.uuid4())}}  # replaced by the caller where it matters
    if method == "PUT":
        return {"files": {"file": DRAFT_DOCUMENT}}
    return {}


def seed_analysis(tenant: uuid.UUID, project_id: str, draft_id: str) -> tuple[str, str, str]:
    """A succeeded analysis of the draft's current revision, with one confirmed requirement and one finding,
    and a baseline of an older revision. Returns (analysis, item, finding) ids."""
    with tenant_session(tenant) as conn:
        revision = conn.execute(
            select(requirement_drafts.c.revision).where(requirement_drafts.c.id == draft_id)
        ).scalar_one()
        common = {"tenant_id": tenant, "draft_id": draft_id}
        analysis = conn.execute(
            insert(requirement_analyses)
            .values(
                common
                | {
                    "project_id": project_id,
                    "revision": revision,
                    "status": "succeeded",
                    "requested_by": "owner",
                    "task": "requirements.analyze@1",
                    "prompt_version": "1",
                }
            )
            .returning(requirement_analyses.c.id)
        ).scalar_one()
        item = conn.execute(
            insert(extracted_requirements)
            .values(
                common
                | {
                    "analysis_id": analysis,
                    "n": 1,
                    "kind": "functional",
                    "text": "Users sign in within 2 seconds",
                    "original_text": "Users sign in within 2 seconds",
                    "confidence": "high",
                    "source": "model",
                    "anchors": [{"kind": "text", "revision": revision, "paragraph": 1, "quote": "x"}],
                    "review": "confirmed",
                }
            )
            .returning(extracted_requirements.c.id)
        ).scalar_one()
        finding = conn.execute(
            insert(requirement_findings)
            .values(
                common | {"analysis_id": analysis, "n": 1, "kind": "open_question", "detail": "Which SSO?"}
            )
            .returning(requirement_findings.c.id)
        ).scalar_one()
        conn.execute(
            insert(requirement_baselines).values(
                common
                | {
                    "project_id": project_id,
                    "revision": revision - 1,
                    "analysis_id": analysis,
                    "requirements": [],
                    "open_questions": [],
                    "sha256": "0" * 64,
                    "approved_by": "owner",
                }
            )
        )
    return str(analysis), str(item), str(finding)
