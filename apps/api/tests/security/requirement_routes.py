"""Shared by the role matrix and the tenant-isolation suite: request bodies for the INPROOM-305 draft
routes."""

import uuid

DRAFT_DOCUMENT = ("draft.md", b"# Draft document")  # PUT re-sends these bytes: same seq, repeatable


def requirements_body(method: str, path: str) -> dict | None:
    """Request bodies for the INPROOM-305 draft routes (shared with the tenant-isolation suite)."""
    if "/requirements" not in path:
        return None
    if method == "POST" and path.endswith("/requirements"):
        return {"json": {"title": "Matrix draft"}}
    if method == "PATCH":
        return {"json": {"title": "World draft"}}  # unchanged: repeatable for every actor
    if method == "POST" and path.endswith("/documents"):
        return {"files": {"files": ("matrix.md", b"# Matrix requirement")}}
    if method == "POST" and path.endswith("/link"):
        return {"json": {"document_id": str(uuid.uuid4())}}  # replaced by the caller where it matters
    if method == "PUT":
        return {"files": {"file": DRAFT_DOCUMENT}}
    return {}
