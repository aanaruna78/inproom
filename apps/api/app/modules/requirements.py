"""Requirement drafts, their documents and revisions (INPROOM-305 / story INPROOM-46, agreed 2026-12-13).

A draft is typed text plus project documents. Every change (title, text, a document added, replaced or
removed) is a new immutable revision that pins each document to its revision and SHA-256, so an analysis
(INPROOM-306) always knows exactly what it read. Documents are ordinary project uploads (INPROOM-28): the same
type sniffing, size limit, malware scan, parsing, provenance and ACLs. Removing one from a draft keeps it in
the project.

Permissions: `project.requirements.edit` (project admin, product owner, tech lead, developer) changes drafts;
`project.read` reads them. Nothing here writes to Jira.
"""

import hashlib
import json
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, File, Header, Query, Request, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Connection, and_, func, insert, or_, select, update

from app import audit
from app.api_errors import ApiError, conflict, precondition_failed
from app.auth import CurrentPrincipal, Principal
from app.authz import authorize
from app.config import get_settings
from app.content import scan as malware
from app.content import store as blobs
from app.db import tenant_session
from app.db_schema import (
    derivatives,
    requirement_draft_documents,
    requirement_drafts,
    requirement_revisions,
    source_objects,
    source_revisions,
)
from app.idempotency import request_fingerprint, run_idempotent
from app.modules import documents
from app.modules.settings import parse_if_match
from app.pagination import decode_cursor, encode_cursor

router = APIRouter(tags=["requirements"])
PROBLEM = {"description": "problem+json"}
BASE = "/v1/projects/{project_id}/requirements"
EDIT = "project.requirements.edit"
MAX_TEXT = 50_000


# ---------------------------------------------------------------- models


class DraftCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=300)
    text: str = Field(default="", max_length=MAX_TEXT)


class DraftUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None = Field(default=None, min_length=1, max_length=300)
    text: str | None = Field(default=None, max_length=MAX_TEXT)


class DocumentLink(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: uuid.UUID


class ParseError(BaseModel):
    code: str | None
    message: str | None


class DraftDocument(BaseModel):
    document_id: str
    title: str
    filename: str
    media_type: str
    size_bytes: int
    seq: int
    sha256: str
    status: str  # the project document's status (e.g. ACTIVE, DELETED)
    parse_status: Literal["PENDING", "READY", "FAILED", "NONE"]
    parse_error: ParseError | None
    scan: str  # "clean" or "not_scanned"
    added_by: str
    added_at: datetime


class PinnedDocument(BaseModel):
    document_id: str
    seq: int
    sha256: str
    filename: str
    media_type: str


class DraftRevision(BaseModel):
    n: int
    title: str
    text: str
    documents: list[PinnedDocument]
    sha256: str
    created_by: str
    created_at: datetime


class Draft(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    title: str
    text: str
    status: Literal["draft", "analyzed", "approved"]
    version: int
    revision: int
    created_by: str
    created_at: datetime
    updated_by: str
    updated_at: datetime
    documents: list[DraftDocument]
    latest_analysis: dict[str, Any] | None = None  # INPROOM-306 fills it


class DraftSummary(BaseModel):
    id: uuid.UUID
    title: str
    status: str
    version: int
    revision: int
    updated_by: str
    updated_at: datetime


class DraftPage(BaseModel):
    items: list[DraftSummary]
    next_cursor: str | None = None


class FileResult(BaseModel):
    filename: str
    outcome: Literal["added", "duplicate", "rejected"]
    document_id: str | None = None
    sha256: str | None = None
    scan: str | None = None
    error: dict[str, Any] | None = None  # {status, code, detail, retryable?} for a rejected file


class UploadResult(BaseModel):
    files: list[FileResult]
    draft: Draft


# ---------------------------------------------------------------- reading


def load_draft(conn: Connection, project_id: uuid.UUID, draft_id: uuid.UUID, *, lock: bool = False) -> dict:
    d = requirement_drafts.c
    stmt = select(requirement_drafts).where(d.project_id == project_id, d.id == draft_id)
    row = conn.execute(stmt.with_for_update() if lock else stmt).mappings().first()
    if row is None:
        raise ApiError(404, "REQUIREMENT_DRAFT_NOT_FOUND", "Not found", "No such requirement draft here")
    return dict(row)


def _parse_state(conn: Connection, revision_id: uuid.UUID | None) -> tuple[str, dict | None]:
    if revision_id is None:
        return "NONE", None
    v = derivatives.c
    row = (
        conn.execute(
            select(v.status, v.error, v.purged_at)
            .where(v.revision_id == revision_id, v.producer == "parse")
            .order_by(v.created_at.desc(), v.id.desc())
            .limit(1)
        )
        .mappings()
        .first()
    )
    if row is None:
        return "NONE", None
    status = row["status"] if row["status"] in ("PENDING", "READY", "FAILED") else "PENDING"
    if row["purged_at"] is not None:
        status = "FAILED"
    error = row["error"] or None
    return status, ({"code": error.get("code"), "message": error.get("message")} if error else None)


def linked_documents(conn: Connection, project_id: uuid.UUID, draft_id: uuid.UUID) -> list[dict[str, Any]]:
    """The draft's documents (not removed), each at its project document's current revision."""
    o, r, link = source_objects.c, source_revisions.c, requirement_draft_documents.c
    rows = conn.execute(
        select(
            link.document_id,
            link.added_by,
            link.added_at,
            o.title,
            o.status,
            r.id.label("revision_id"),
            r.seq,
            r.content_sha256,
            r.size_bytes,
            r.media_type,
            r.acl,
        )
        .select_from(
            requirement_draft_documents.join(
                source_objects,
                and_(
                    o.project_id == project_id,
                    o.source_kind == "upload",
                    o.source_id == project_id,
                    o.external_id == link.document_id,
                ),
            ).outerjoin(source_revisions, r.id == o.current_revision_id)
        )
        .where(link.draft_id == draft_id, link.removed_at.is_(None))
        .order_by(link.added_at, link.document_id)
    ).mappings()
    out = []
    for row in rows:
        acl = row["acl"] or {}
        parse_status, parse_error = _parse_state(conn, row["revision_id"])
        out.append(
            {
                "document_id": row["document_id"],
                "title": row["title"] or acl.get("filename") or "document",
                "filename": acl.get("filename") or row["title"] or "document",
                "media_type": row["media_type"] or "application/octet-stream",
                "size_bytes": row["size_bytes"] or 0,
                "seq": row["seq"] or 0,
                "sha256": row["content_sha256"] or "",
                "status": row["status"],
                "parse_status": parse_status,
                "parse_error": parse_error,
                "scan": acl.get("scan", malware.NOT_SCANNED),
                "added_by": row["added_by"],
                "added_at": row["added_at"],
            }
        )
    return out


def draft_body(conn: Connection, row: dict[str, Any]) -> dict[str, Any]:
    from app.requirements import analysis  # INPROOM-306

    body = {k: row[k] for k in Draft.model_fields if k in row}
    body["documents"] = linked_documents(conn, row["project_id"], row["id"])
    body["latest_analysis"] = analysis.latest_summary(conn, row)
    return Draft(**body).model_dump(mode="json")


# ---------------------------------------------------------------- writing


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def new_revision(conn: Connection, principal: Principal, row: dict[str, Any], **changes: Any) -> dict:
    """Apply `changes` (title, text) and record the next immutable revision, pinning every linked document.
    Any change reopens an analyzed or approved draft."""
    d = requirement_drafts.c
    title = changes.get("title", row["title"])
    text = changes.get("text", row["text"])
    docs = linked_documents(conn, row["project_id"], row["id"])
    pinned = [{k: doc[k] for k in ("document_id", "seq", "sha256", "filename", "media_type")} for doc in docs]
    n = row["revision"] + 1
    snapshot = {"title": title, "text": text, "documents": pinned}
    digest = hashlib.sha256(_canonical(snapshot).encode()).hexdigest()
    conn.execute(
        insert(requirement_revisions).values(
            tenant_id=row["tenant_id"],
            draft_id=row["id"],
            n=n,
            title=title,
            text=text,
            documents=pinned,
            sha256=digest,
            created_by=principal.user_id,
        )
    )
    conn.execute(
        update(requirement_drafts)
        .where(d.id == row["id"])
        .values(
            title=title,
            text=text,
            status="draft",
            version=row["version"] + 1,
            revision=n,
            updated_by=principal.user_id,
            updated_at=func.now(),
        )
    )
    return dict(conn.execute(select(requirement_drafts).where(d.id == row["id"])).mappings().one())


def _writable(conn: Connection, principal: Principal, project: dict[str, Any], uploads: bool = False) -> None:
    if project["status"] == "ARCHIVED":
        raise conflict("PROJECT_ARCHIVED", "Archived projects are read-only; restore the project first")
    if uploads:
        documents._writable(conn, principal.tenant_id, project)


def _record(conn, principal, request: Request, action: str, project_id, draft_id, payload: dict) -> None:
    audit.record(
        conn,
        principal,
        action,
        "requirement_draft",
        str(draft_id),
        trace_id=getattr(request.state, "trace_id", None),
        payload=payload,
        project_id=project_id,
    )


def _expected(if_match: str | None) -> int:
    return parse_if_match(if_match, "draft")


def _stale(row: dict[str, Any], expected: int) -> None:
    if row["version"] != expected:
        raise precondition_failed(f"The draft was changed meanwhile; it is at version {row['version']}")


# ---------------------------------------------------------------- routes: drafts


@router.post(
    BASE,
    response_model=Draft,
    status_code=201,
    summary="Create a requirement draft from typed text (documents are added next). Contributors",
    responses={403: PROBLEM, 404: PROBLEM, 409: PROBLEM, 422: PROBLEM},
)
def create_draft(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    payload: Annotated[DraftCreate, Body()],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    def handler(conn: Connection) -> tuple[int, dict[str, Any]]:
        access = authorize(conn, principal, request, EDIT, project_id)
        _writable(conn, principal, access.project)
        draft_id = uuid.uuid4()
        conn.execute(
            insert(requirement_drafts).values(
                id=draft_id,
                tenant_id=principal.tenant_id,
                project_id=project_id,
                title=payload.title.strip() or payload.title,
                text=payload.text,
                version=0,
                revision=0,
                created_by=principal.user_id,
                updated_by=principal.user_id,
            )
        )
        row = new_revision(conn, principal, load_draft(conn, project_id, draft_id))
        _record(
            conn,
            principal,
            request,
            "requirements.draft.created",
            project_id,
            draft_id,
            {"title": row["title"], "chars": len(row["text"]), "revision": row["revision"]},
        )
        return 201, draft_body(conn, row)

    fingerprint = request_fingerprint("POST", BASE.format(project_id=project_id), payload.model_dump())
    return run_idempotent(principal.tenant_id, idempotency_key, fingerprint, handler)


@router.get(BASE, response_model=DraftPage, summary="The project's requirement drafts, newest first")
def list_drafts(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: str | None = None,
) -> DraftPage:
    d = requirement_drafts.c
    with tenant_session(principal.tenant_id) as conn:
        authorize(conn, principal, request, "project.read", project_id)
        stmt = select(requirement_drafts).where(d.project_id == project_id)
        if cursor:
            at, row_id = decode_cursor(cursor)
            stmt = stmt.where(or_(d.created_at < at, and_(d.created_at == at, d.id < row_id)))
        rows = [
            dict(r)
            for r in conn.execute(stmt.order_by(d.created_at.desc(), d.id.desc()).limit(limit + 1)).mappings()
        ]
    more, rows = len(rows) > limit, rows[:limit]
    return DraftPage(
        items=[DraftSummary(**{k: r[k] for k in DraftSummary.model_fields}) for r in rows],
        next_cursor=encode_cursor(rows[-1]["created_at"], rows[-1]["id"]) if more else None,
    )


@router.get(
    BASE + "/{draft_id}",
    response_model=Draft,
    summary="A draft: its documents with live status, and its latest analysis",
    responses={403: PROBLEM, 404: PROBLEM},
)
def get_draft(
    request: Request,
    response: Response,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    draft_id: uuid.UUID,
):
    with tenant_session(principal.tenant_id) as conn:
        authorize(conn, principal, request, "project.read", project_id)
        body = draft_body(conn, load_draft(conn, project_id, draft_id))
    response.headers["ETag"] = f'"{body["version"]}"'
    return body


@router.patch(
    BASE + "/{draft_id}",
    response_model=Draft,
    summary="Change a draft's title or text (If-Match: its version); a change is a new revision",
    responses={403: PROBLEM, 404: PROBLEM, 409: PROBLEM, 412: PROBLEM, 422: PROBLEM, 428: PROBLEM},
)
def update_draft(
    request: Request,
    response: Response,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    draft_id: uuid.UUID,
    payload: Annotated[DraftUpdate, Body()],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
):
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, EDIT, project_id)
        _writable(conn, principal, access.project)
        expected = _expected(if_match)
        row = load_draft(conn, project_id, draft_id, lock=True)
        _stale(row, expected)
        changes = {k: v for k, v in payload.model_dump(exclude_none=True).items() if v != row[k]}
        if changes:
            row = new_revision(conn, principal, row, **changes)
            _record(
                conn,
                principal,
                request,
                "requirements.draft.updated",
                project_id,
                draft_id,
                {"fields": sorted(changes), "revision": row["revision"], "chars": len(row["text"])},
            )
        body = draft_body(conn, row)
    response.headers["ETag"] = f'"{body["version"]}"'
    return body


# ---------------------------------------------------------------- routes: documents


def _rejected(filename: str, exc: ApiError) -> FileResult:
    error = {"status": exc.status, "code": exc.code, "detail": exc.detail}
    if exc.extra.get("retryable"):
        error["retryable"] = True
    return FileResult(filename=filename, outcome="rejected", error=error)


@router.post(
    BASE + "/{draft_id}/documents",
    response_model=UploadResult,
    summary="Upload documents into the draft (PDF, DOCX, Markdown, HTML, text). Each file gets its own "
    "result; accepted files become project documents and a new draft revision",
    responses={403: PROBLEM, 404: PROBLEM, 409: PROBLEM, 422: PROBLEM},
)
async def upload_documents(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    draft_id: uuid.UUID,
    files: Annotated[list[UploadFile], File(description="The documents")],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    limit = get_settings().requirements_max_files
    with tenant_session(principal.tenant_id) as conn:  # before reading or scanning anything
        access = authorize(conn, principal, request, EDIT, project_id)
        _writable(conn, principal, access.project, uploads=True)
        load_draft(conn, project_id, draft_id)
    if not files or len(files) > limit:
        raise ApiError(422, "TOO_MANY_FILES", "Too many files", f"Send 1 to {limit} files per request")
    accepted: list[tuple[str, bytes, str, str]] = []  # filename, data, media type, scan verdict
    results: list[FileResult | None] = []
    for file in files:
        filename = documents.clean_filename(file.filename)
        try:
            data = await documents._read(file)
            media_type = documents.sniff(data, filename)
            verdict = documents.scanned(data, principal, request, project_id, filename)
        except ApiError as exc:
            results.append(_rejected(filename, exc))
            continue
        accepted.append((filename, data, media_type, verdict))
        results.append(None)
    shas = [blobs.sha256(data) for _, data, _, _ in accepted]

    def handler(conn: Connection) -> tuple[int, dict[str, Any]]:
        access = authorize(conn, principal, request, EDIT, project_id, lock=True)
        _writable(conn, principal, access.project, uploads=True)
        row = load_draft(conn, project_id, draft_id, lock=True)
        have = {doc["sha256"]: doc["document_id"] for doc in linked_documents(conn, project_id, draft_id)}
        done, added = [], 0
        queue = iter(accepted)
        for slot in results:
            if slot is not None:
                done.append(slot)
                continue
            filename, data, media_type, verdict = next(queue)
            digest = blobs.sha256(data)
            if digest in have:
                done.append(
                    FileResult(
                        filename=filename, outcome="duplicate", document_id=have[digest], sha256=digest
                    )
                )
                continue
            document_id = str(uuid.uuid4())
            stored = documents._store(
                conn, principal, project_id, document_id, data, media_type, filename, filename, verdict
            )
            _link(conn, principal, row, document_id)
            documents._audit(
                conn,
                principal,
                request,
                "content.upload",
                project_id,
                document_id,
                {
                    "sha256": digest,
                    "filename": filename,
                    "title": filename,
                    "type": media_type,
                    "scan": verdict,
                },
            )
            _record(
                conn,
                principal,
                request,
                "requirements.document.added",
                project_id,
                draft_id,
                {"document_id": document_id, "seq": stored.seq, "sha256": digest, "scan": verdict},
            )
            have[digest] = document_id
            added += 1
            done.append(
                FileResult(
                    filename=filename, outcome="added", document_id=document_id, sha256=digest, scan=verdict
                )
            )
        if added:
            row = new_revision(conn, principal, row)
        out = UploadResult(files=done, draft=Draft(**draft_body(conn, row)))
        return 200, out.model_dump(mode="json")

    body = {
        "draft": str(draft_id),
        "files": [
            r.model_dump() if r is not None else None for r in results
        ],  # rejected files are part of the request
        "accepted": shas,
    }
    path = f"{BASE.format(project_id=project_id)}/{draft_id}/documents"
    fingerprint = request_fingerprint("POST", path, body)
    return run_idempotent(principal.tenant_id, idempotency_key, fingerprint, handler)


def _link(conn: Connection, principal: Principal, row: dict[str, Any], document_id: str) -> bool:
    """Link (or re-link) a document; False if it was already linked."""
    link = requirement_draft_documents.c
    found = (
        conn.execute(
            select(requirement_draft_documents).where(
                link.draft_id == row["id"], link.document_id == document_id
            )
        )
        .mappings()
        .first()
    )
    if found is None:
        conn.execute(
            insert(requirement_draft_documents).values(
                tenant_id=row["tenant_id"],
                draft_id=row["id"],
                document_id=document_id,
                added_by=principal.user_id,
                added_at=func.clock_timestamp(),  # distinct within one request: documents keep upload order
            )
        )
        return True
    if found["removed_at"] is None:
        return False
    conn.execute(
        update(requirement_draft_documents)
        .where(link.draft_id == row["id"], link.document_id == document_id)
        .values(removed_at=None, added_by=principal.user_id, added_at=func.clock_timestamp())
    )
    return True


def _linked(conn: Connection, row: dict[str, Any], document_id: str) -> bool:
    link = requirement_draft_documents.c
    return (
        conn.execute(
            select(link.document_id).where(
                link.draft_id == row["id"], link.document_id == document_id, link.removed_at.is_(None)
            )
        ).first()
        is not None
    )


@router.post(
    BASE + "/{draft_id}/documents/link",
    response_model=Draft,
    summary="Use an existing project document in the draft (a new revision unless it is already used)",
    responses={403: PROBLEM, 404: PROBLEM, 409: PROBLEM},
)
def link_document(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    draft_id: uuid.UUID,
    payload: Annotated[DocumentLink, Body()],
):
    document_id = str(payload.document_id)
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, EDIT, project_id)
        _writable(conn, principal, access.project)
        row = load_draft(conn, project_id, draft_id, lock=True)
        item = documents._item(conn, project_id, document_id)
        if item["status"] == "DELETED":
            raise ApiError(404, "DOCUMENT_NOT_FOUND", "Not found", "The document was deleted")
        if _link(conn, principal, row, document_id):
            row = new_revision(conn, principal, row)
            _record(
                conn,
                principal,
                request,
                "requirements.document.added",
                project_id,
                draft_id,
                {"document_id": document_id, "linked": True, "revision": row["revision"]},
            )
        return draft_body(conn, row)


@router.put(
    BASE + "/{draft_id}/documents/{document_id}",
    response_model=Draft,
    summary="Replace a draft document's content (If-Match: the document's seq); identical bytes add nothing",
    responses={s: PROBLEM for s in (403, 404, 409, 412, 413, 415, 428)},
)
async def replace_document(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    draft_id: uuid.UUID,
    document_id: uuid.UUID,
    file: Annotated[UploadFile, File(description="The new content")],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
):
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, EDIT, project_id)
        _writable(conn, principal, access.project, uploads=True)
        if not _linked(conn, load_draft(conn, project_id, draft_id), str(document_id)):
            raise ApiError(404, "DOCUMENT_NOT_FOUND", "Not found", "The document is not part of this draft")
    data = await documents._read(file)
    filename = documents.clean_filename(file.filename)
    media_type = documents.sniff(data, filename)
    verdict = documents.scanned(data, principal, request, project_id, filename)
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, EDIT, project_id, lock=True)
        _writable(conn, principal, access.project, uploads=True)
        row = load_draft(conn, project_id, draft_id, lock=True)
        if not _linked(conn, row, str(document_id)):
            raise ApiError(404, "DOCUMENT_NOT_FOUND", "Not found", "The document is not part of this draft")
        item = documents._item(conn, project_id, str(document_id))
        if item["status"] == "DELETED":
            raise ApiError(404, "DOCUMENT_NOT_FOUND", "Not found", "The document was deleted")
        if if_match is None:
            raise ApiError(
                428, "PRECONDITION_REQUIRED", "If-Match required", "Send If-Match with the document's seq"
            )
        if if_match.strip().strip('"') != str(item["revisions"]):
            raise precondition_failed(f"The document is at revision {item['revisions']}")
        stored = documents._store(
            conn, principal, project_id, str(document_id), data, media_type, item["title"], filename, verdict
        )
        if stored.created:
            documents._audit(
                conn,
                principal,
                request,
                "content.replace",
                project_id,
                str(document_id),
                {"sha256": stored.content_sha256, "filename": filename, "seq": stored.seq, "scan": verdict},
            )
            row = new_revision(conn, principal, row)
            _record(
                conn,
                principal,
                request,
                "requirements.document.replaced",
                project_id,
                draft_id,
                {"document_id": str(document_id), "seq": stored.seq, "sha256": stored.content_sha256},
            )
        return draft_body(conn, row)


@router.delete(
    BASE + "/{draft_id}/documents/{document_id}",
    status_code=204,
    summary="Stop using a document in the draft (the project document stays); a new revision",
    responses={403: PROBLEM, 404: PROBLEM, 409: PROBLEM},
)
def remove_document(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    draft_id: uuid.UUID,
    document_id: uuid.UUID,
):
    link = requirement_draft_documents.c
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, EDIT, project_id)
        _writable(conn, principal, access.project)
        row = load_draft(conn, project_id, draft_id, lock=True)
        if not _linked(conn, row, str(document_id)):
            raise ApiError(404, "DOCUMENT_NOT_FOUND", "Not found", "The document is not part of this draft")
        conn.execute(
            update(requirement_draft_documents)
            .where(link.draft_id == draft_id, link.document_id == str(document_id))
            .values(removed_at=func.now())
        )
        row = new_revision(conn, principal, row)
        _record(
            conn,
            principal,
            request,
            "requirements.document.removed",
            project_id,
            draft_id,
            {"document_id": str(document_id), "revision": row["revision"]},
        )
    return Response(status_code=204)


# ---------------------------------------------------------------- routes: revisions


def _revision(r: dict[str, Any]) -> DraftRevision:
    return DraftRevision(**{k: r[k] for k in DraftRevision.model_fields})


@router.get(
    BASE + "/{draft_id}/revisions",
    response_model=list[DraftRevision],
    summary="Every revision of the draft, newest first, each with its pinned documents",
    responses={403: PROBLEM, 404: PROBLEM},
)
def list_revisions(request: Request, principal: CurrentPrincipal, project_id: uuid.UUID, draft_id: uuid.UUID):
    v = requirement_revisions.c
    with tenant_session(principal.tenant_id) as conn:
        authorize(conn, principal, request, "project.read", project_id)
        load_draft(conn, project_id, draft_id)
        rows = conn.execute(select(requirement_revisions).where(v.draft_id == draft_id).order_by(v.n.desc()))
        return [_revision(dict(r)) for r in rows.mappings()]


@router.get(
    BASE + "/{draft_id}/revisions/{n}",
    response_model=DraftRevision,
    summary="One revision of the draft",
    responses={403: PROBLEM, 404: PROBLEM},
)
def get_revision(
    request: Request, principal: CurrentPrincipal, project_id: uuid.UUID, draft_id: uuid.UUID, n: int
):
    v = requirement_revisions.c
    with tenant_session(principal.tenant_id) as conn:
        authorize(conn, principal, request, "project.read", project_id)
        load_draft(conn, project_id, draft_id)
        stmt = select(requirement_revisions).where(v.draft_id == draft_id, v.n == n)
        row = conn.execute(stmt).mappings().first()
        if row is None:
            raise ApiError(404, "REVISION_NOT_FOUND", "Not found", f"The draft has no revision {n}")
        return _revision(dict(row))
