"""Requirement analyses, review, notes and the approved baseline (INPROOM-306 / story INPROOM-46).

`POST …/analyses` queues one `requirements` job for the draft's current revision (app/requirements/job.py).
Reading an analysis says whether it is stale (the draft or a pinned document moved on) and withholds citations
of documents the reader can no longer see. Contributors review (`project.requirements.edit`); owners approve
(`project.requirements.approve`) a current, fully reviewed analysis as an immutable baseline. Nothing here
writes to Jira.
"""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Connection, func, insert, select, update

from app import audit
from app.api_errors import ApiError, conflict, precondition_failed
from app.auth import CurrentPrincipal, Principal
from app.authz import authorize
from app.db import tenant_session
from app.db_schema import (
    extracted_requirements,
    requirement_analyses,
    requirement_baselines,
    requirement_drafts,
    requirement_findings,
    requirement_notes,
)
from app.idempotency import request_fingerprint, run_idempotent
from app.models import tasks
from app.modules.requirements import BASE, EDIT, linked_documents, load_draft, new_revision
from app.modules.settings import parse_if_match
from app.requirements import analysis as an
from app.sync import queue

router = APIRouter(tags=["requirements"])
PROBLEM = {"description": "problem+json"}
APPROVE = "project.requirements.approve"
DRAFT = BASE + "/{draft_id}"


# ---------------------------------------------------------------- models


class AnalyzeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1)


class RequirementCitation(BaseModel):
    kind: str | None
    withheld: bool
    reason: str | None = None  # e.g. DELETED, PURGED, SOURCE_DISABLED, CLASSIFICATION_EXCEEDS_PROJECT
    revision: int | None = None  # typed text
    paragraph: int | None = None
    document_id: str | None = None  # a document section
    seq: int | None = None
    sha256: str | None = None
    filename: str | None = None
    title: str | None = None
    section: str | None = None
    anchor: str | None = None
    heading: str | None = None
    page: int | None = None
    quote: str | None = None


class RequirementItem(BaseModel):
    id: uuid.UUID
    n: int
    kind: str
    text: str | None  # None while withheld: generated from a source the reader may not see (INPROOM-309)
    original_text: str | None
    confidence: str
    source: Literal["model", "user"]
    review: Literal["proposed", "confirmed", "edited", "rejected"]
    reviewed_by: str | None
    reviewed_at: datetime | None
    version: int
    citations: list[RequirementCitation]
    withheld: bool


class FindingOut(BaseModel):
    id: uuid.UUID
    n: int
    kind: str
    detail: str | None  # None while withheld
    requirements: list[int]
    resolved: bool
    resolution: str | None
    resolved_by: str | None
    resolved_at: datetime | None
    version: int
    citations: list[RequirementCitation]
    withheld: bool


class Analysis(BaseModel):
    id: uuid.UUID
    draft_id: uuid.UUID
    revision: int
    status: Literal["queued", "waiting", "running", "succeeded", "failed"]
    stale: bool
    error: dict[str, Any] | None
    task: str
    prompt_version: str
    model: str | None
    call_id: uuid.UUID | None
    requested_by: str
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    requirements: list[RequirementItem]
    findings: list[FindingOut]


class AnalysisList(BaseModel):
    items: list[Analysis]


class ItemReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    review: Literal["confirmed", "edited", "rejected"]
    text: str | None = Field(default=None, min_length=1, max_length=4000)


class ItemCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=4000)
    kind: Literal["functional", "non_functional", "constraint", "assumption"]


class FindingUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    resolved: bool
    note: str | None = Field(default=None, max_length=4000)


class NoteCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=10_000)


class Note(BaseModel):
    id: uuid.UUID
    text: str
    author: str
    created_at: datetime


class Baseline(BaseModel):
    id: uuid.UUID
    draft_id: uuid.UUID
    revision: int
    analysis_id: uuid.UUID
    requirements: list[dict[str, Any]]  # as approved; an entry citing a hidden source shows no content
    open_questions: list[dict[str, Any]]
    withheld: bool  # some entries are withheld now; `sha256` is still the digest of the stored snapshot
    sha256: str
    approved_by: str
    approved_at: datetime


# ---------------------------------------------------------------- helpers


def _trace(request: Request) -> str | None:
    return getattr(request.state, "trace_id", None)


def _record(
    conn, principal: Principal, request: Request, action: str, project_id, target: str, payload: dict
):
    audit.record(
        conn,
        principal,
        action,
        "requirement_draft",
        target,
        trace_id=_trace(request),
        payload=payload,
        project_id=project_id,
    )


def _analysis(conn: Connection, draft_id: uuid.UUID, analysis_id: uuid.UUID, lock: bool = False) -> dict:
    a = requirement_analyses.c
    stmt = select(requirement_analyses).where(a.draft_id == draft_id, a.id == analysis_id)
    row = conn.execute(stmt.with_for_update() if lock else stmt).mappings().first()
    if row is None:
        raise ApiError(404, "ANALYSIS_NOT_FOUND", "Not found", "No such analysis of this draft")
    return dict(row)


def _version(value: str | None, what: str) -> int:
    return parse_if_match(value, what)


GENERATED = ("text", "original_text", "detail")  # content written from the cited sources


def shown(seen: an.Visibility, r: dict[str, Any]) -> dict[str, Any]:
    """`r` as the reader may see it now (INPROOM-309): when any cited source is hidden, the citations show
    only the reason and the generated content is withheld too, because it was written from that source."""
    cites, withheld = seen.show(r["anchors"])
    out = dict(r) | {"citations": cites, "withheld": withheld}
    if withheld:
        out |= {k: None for k in GENERATED if k in r}
    return out


def body(conn: Connection, principal: Principal, project: dict, draft: dict, row: dict) -> dict[str, Any]:
    seen = an.Visibility(conn, principal.tenant_id, project)
    e, f = extracted_requirements.c, requirement_findings.c
    items = []
    for r in conn.execute(
        select(extracted_requirements).where(e.analysis_id == row["id"]).order_by(e.n)
    ).mappings():
        v = shown(seen, dict(r))
        items.append(RequirementItem(**{k: v[k] for k in RequirementItem.model_fields if k in v}))
    findings = []
    for r in conn.execute(
        select(requirement_findings).where(f.analysis_id == row["id"]).order_by(f.n)
    ).mappings():
        v = shown(seen, dict(r))
        findings.append(FindingOut(**{k: v[k] for k in FindingOut.model_fields if k in v}))
    out = Analysis(
        **{k: row[k] for k in Analysis.model_fields if k in row},
        stale=an.stale(conn, row, draft),
        requirements=items,
        findings=findings,
    )
    return out.model_dump(mode="json")


def _readable(conn, principal, request, project_id, draft_id) -> tuple[dict, dict]:
    access = authorize(conn, principal, request, "project.read", project_id)
    return access.project, load_draft(conn, project_id, draft_id)


def _editable(conn, principal, request, project_id, draft_id, permission: str = EDIT) -> tuple[dict, dict]:
    access = authorize(conn, principal, request, permission, project_id)
    if access.project["status"] == "ARCHIVED":
        raise conflict("PROJECT_ARCHIVED", "Archived projects are read-only; restore the project first")
    return access.project, load_draft(conn, project_id, draft_id, lock=True)


def _reviewable(conn: Connection, draft: dict, analysis_id: uuid.UUID) -> dict:
    row = _analysis(conn, draft["id"], analysis_id, lock=True)
    if row["status"] != "succeeded":
        raise conflict("ANALYSIS_NOT_READY", f"The analysis is {row['status']}; review a succeeded one")
    if an.stale(conn, row, draft):
        raise conflict(
            "ANALYSIS_STALE", "The draft changed after this analysis; analyse the current revision"
        )
    return row


# ---------------------------------------------------------------- analyses


@router.post(
    DRAFT + "/analyses",
    response_model=Analysis,
    status_code=202,
    summary="Analyse the draft's current revision (queued; poll the analysis). Contributors",
    responses={s: PROBLEM for s in (403, 404, 409, 422)},
)
def queue_analysis(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    draft_id: uuid.UUID,
    payload: Annotated[AnalyzeRequest, Body()],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    def handler(conn: Connection) -> tuple[int, dict[str, Any]]:
        project, draft = _editable(conn, principal, request, project_id, draft_id)
        if payload.revision != draft["revision"]:
            raise conflict(
                "REVISION_NOT_CURRENT",
                f"Revision {payload.revision} is not current; the draft is at {draft['revision']}",
            )
        rev = an.revision_row(conn, draft_id, draft["revision"])
        linked = {(x["document_id"], x["seq"]) for x in linked_documents(conn, project_id, draft_id)}
        if linked != {(x["document_id"], x["seq"]) for x in rev["documents"]}:
            # INPROOM-311: a linked document was replaced outside the draft (the project documents route).
            # Analysing again pins the documents as they are now, in a new immutable revision.
            draft = new_revision(conn, principal, draft)
            _record(
                conn,
                principal,
                request,
                "requirements.draft.updated",
                project_id,
                str(draft_id),
                {"fields": ["documents"], "revision": draft["revision"], "chars": len(draft["text"])},
            )
            rev = an.revision_row(conn, draft_id, draft["revision"])
        if not an.paragraphs(rev["text"]) and not rev["documents"]:
            raise ApiError(
                422, "NOTHING_TO_ANALYZE", "Nothing to analyse", "Type the requirements or add documents"
            )
        a = requirement_analyses.c
        active = (
            conn.execute(
                select(requirement_analyses).where(
                    a.draft_id == draft_id, a.revision == draft["revision"], a.status.in_(an.ACTIVE)
                )
            )
            .mappings()
            .first()
        )
        if active is not None:
            return 202, body(conn, principal, project, draft, dict(active))
        row = dict(
            conn.execute(
                insert(requirement_analyses)
                .values(
                    tenant_id=principal.tenant_id,
                    project_id=project_id,
                    draft_id=draft_id,
                    revision=draft["revision"],
                    requested_by=principal.user_id,
                    requester_roles=sorted(principal.roles),
                    task=tasks.REQUIREMENTS_ANALYZE.name,
                    prompt_version=tasks.REQUIREMENTS_ANALYZE.prompt_version,
                )
                .returning(*requirement_analyses.c)
            )
            .mappings()
            .one()
        )
        queue.enqueue(conn, principal.tenant_id, project_id, "requirements", row["id"], "manual")
        _record(
            conn,
            principal,
            request,
            "requirements.analysis.queued",
            project_id,
            str(draft_id),
            {"analysis_id": str(row["id"]), "revision": row["revision"]},
        )
        return 202, body(conn, principal, project, draft, row)

    path = f"{BASE.format(project_id=project_id)}/{draft_id}/analyses"
    fingerprint = request_fingerprint("POST", path, payload.model_dump())
    return run_idempotent(principal.tenant_id, idempotency_key, fingerprint, handler)


@router.get(
    DRAFT + "/analyses",
    response_model=AnalysisList,
    summary="The draft's analyses, newest first (latest=true: only the newest)",
    responses={403: PROBLEM, 404: PROBLEM},
)
def list_analyses(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    draft_id: uuid.UUID,
    latest: bool = False,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
):
    a = requirement_analyses.c
    with tenant_session(principal.tenant_id) as conn:
        project, draft = _readable(conn, principal, request, project_id, draft_id)
        rows = conn.execute(
            select(requirement_analyses)
            .where(a.draft_id == draft_id)
            .order_by(a.created_at.desc(), a.id.desc())
            .limit(1 if latest else limit)
        ).mappings()
        return {"items": [body(conn, principal, project, draft, dict(r)) for r in rows]}


@router.get(
    DRAFT + "/analyses/{analysis_id}",
    response_model=Analysis,
    summary="One analysis: status, stale, cited requirements and findings",
    responses={403: PROBLEM, 404: PROBLEM},
)
def get_analysis(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    draft_id: uuid.UUID,
    analysis_id: uuid.UUID,
):
    with tenant_session(principal.tenant_id) as conn:
        project, draft = _readable(conn, principal, request, project_id, draft_id)
        return body(conn, principal, project, draft, _analysis(conn, draft_id, analysis_id))


# ---------------------------------------------------------------- review


@router.patch(
    DRAFT + "/analyses/{analysis_id}/items/{item_id}",
    response_model=RequirementItem,
    summary="Confirm, edit or reject an extracted requirement (If-Match: its version)",
    responses={s: PROBLEM for s in (403, 404, 409, 412, 422, 428)},
)
def review_item(
    request: Request,
    response: Response,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    draft_id: uuid.UUID,
    analysis_id: uuid.UUID,
    item_id: uuid.UUID,
    payload: Annotated[ItemReview, Body()],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
):
    e = extracted_requirements.c
    with tenant_session(principal.tenant_id) as conn:
        project, draft = _editable(conn, principal, request, project_id, draft_id)
        if payload.review == "edited" and payload.text is None:
            raise ApiError(422, "TEXT_REQUIRED", "Text required", "An edit needs the new text")
        expected = _version(if_match, "requirement")
        row = _reviewable(conn, draft, analysis_id)
        item = (
            conn.execute(
                select(extracted_requirements)
                .where(e.analysis_id == row["id"], e.id == item_id)
                .with_for_update()
            )
            .mappings()
            .first()
        )
        if item is None:
            raise ApiError(404, "REQUIREMENT_NOT_FOUND", "Not found", "No such requirement in this analysis")
        if item["version"] != expected:
            raise precondition_failed(
                f"The requirement was changed meanwhile; it is at version {item['version']}"
            )
        text = payload.text if payload.review == "edited" else item["text"]
        conn.execute(
            update(extracted_requirements)
            .where(e.id == item_id)
            .values(
                review=payload.review,
                text=text,
                reviewed_by=principal.user_id,
                reviewed_at=func.now(),
                version=item["version"] + 1,
            )
        )
        _record(
            conn,
            principal,
            request,
            "requirements.item.reviewed",
            project_id,
            str(draft_id),
            {"analysis_id": str(row["id"]), "n": item["n"], "review": payload.review},
        )
        out = [
            i for i in body(conn, principal, project, draft, row)["requirements"] if i["id"] == str(item_id)
        ][0]
    response.headers["ETag"] = f'"{out["version"]}"'
    return out


@router.post(
    DRAFT + "/analyses/{analysis_id}/items",
    response_model=RequirementItem,
    status_code=201,
    summary="Add a requirement by hand to the current analysis (counted as reviewed)",
    responses={s: PROBLEM for s in (403, 404, 409, 422)},
)
def add_item(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    draft_id: uuid.UUID,
    analysis_id: uuid.UUID,
    payload: Annotated[ItemCreate, Body()],
):
    e = extracted_requirements.c
    with tenant_session(principal.tenant_id) as conn:
        project, draft = _editable(conn, principal, request, project_id, draft_id)
        row = _reviewable(conn, draft, analysis_id)
        n = (conn.execute(select(func.max(e.n)).where(e.analysis_id == row["id"])).scalar() or 0) + 1
        item_id = conn.execute(
            insert(extracted_requirements)
            .values(
                tenant_id=principal.tenant_id,
                analysis_id=row["id"],
                draft_id=draft_id,
                n=n,
                kind=payload.kind,
                text=payload.text,
                original_text=payload.text,
                confidence="high",
                source="user",
                anchors=[],
                review="confirmed",
                reviewed_by=principal.user_id,
                reviewed_at=func.now(),
            )
            .returning(e.id)
        ).scalar_one()
        _record(
            conn,
            principal,
            request,
            "requirements.item.reviewed",
            project_id,
            str(draft_id),
            {"analysis_id": str(row["id"]), "n": n, "review": "added"},
        )
        return [
            i for i in body(conn, principal, project, draft, row)["requirements"] if i["id"] == str(item_id)
        ][0]


@router.patch(
    DRAFT + "/analyses/{analysis_id}/findings/{finding_id}",
    response_model=FindingOut,
    summary="Resolve or reopen a finding, with a note (If-Match: its version)",
    responses={s: PROBLEM for s in (403, 404, 409, 412, 422, 428)},
)
def resolve_finding(
    request: Request,
    response: Response,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    draft_id: uuid.UUID,
    analysis_id: uuid.UUID,
    finding_id: uuid.UUID,
    payload: Annotated[FindingUpdate, Body()],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
):
    f = requirement_findings.c
    with tenant_session(principal.tenant_id) as conn:
        project, draft = _editable(conn, principal, request, project_id, draft_id)
        expected = _version(if_match, "finding")
        row = _reviewable(conn, draft, analysis_id)
        found = (
            conn.execute(
                select(requirement_findings)
                .where(f.analysis_id == row["id"], f.id == finding_id)
                .with_for_update()
            )
            .mappings()
            .first()
        )
        if found is None:
            raise ApiError(404, "FINDING_NOT_FOUND", "Not found", "No such finding in this analysis")
        if found["version"] != expected:
            raise precondition_failed(
                f"The finding was changed meanwhile; it is at version {found['version']}"
            )
        conn.execute(
            update(requirement_findings)
            .where(f.id == finding_id)
            .values(
                resolved=payload.resolved,
                resolution=payload.note,
                resolved_by=principal.user_id if payload.resolved else None,
                resolved_at=func.now() if payload.resolved else None,
                version=found["version"] + 1,
            )
        )
        _record(
            conn,
            principal,
            request,
            "requirements.finding.resolved",
            project_id,
            str(draft_id),
            {"analysis_id": str(row["id"]), "n": found["n"], "resolved": payload.resolved},
        )
        out = [
            x for x in body(conn, principal, project, draft, row)["findings"] if x["id"] == str(finding_id)
        ][0]
    response.headers["ETag"] = f'"{out["version"]}"'
    return out


# ---------------------------------------------------------------- notes


@router.post(
    DRAFT + "/notes",
    response_model=Note,
    status_code=201,
    summary="Add a note to the draft",
    responses={s: PROBLEM for s in (403, 404, 409, 422)},
)
def add_note(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    draft_id: uuid.UUID,
    payload: Annotated[NoteCreate, Body()],
):
    with tenant_session(principal.tenant_id) as conn:
        _editable(conn, principal, request, project_id, draft_id)
        row = (
            conn.execute(
                insert(requirement_notes)
                .values(
                    tenant_id=principal.tenant_id,
                    draft_id=draft_id,
                    text=payload.text,
                    author=principal.user_id,
                )
                .returning(*requirement_notes.c)
            )
            .mappings()
            .one()
        )
        _record(
            conn,
            principal,
            request,
            "requirements.note.added",
            project_id,
            str(draft_id),
            {"note_id": str(row["id"]), "chars": len(payload.text)},
        )
        return Note(**{k: row[k] for k in Note.model_fields})


@router.get(DRAFT + "/notes", response_model=list[Note], summary="The draft's notes, oldest first")
def list_notes(request: Request, principal: CurrentPrincipal, project_id: uuid.UUID, draft_id: uuid.UUID):
    n = requirement_notes.c
    with tenant_session(principal.tenant_id) as conn:
        _readable(conn, principal, request, project_id, draft_id)
        rows = conn.execute(
            select(requirement_notes).where(n.draft_id == draft_id).order_by(n.created_at, n.id)
        )
        return [Note(**{k: r[k] for k in Note.model_fields}) for r in rows.mappings()]


# ---------------------------------------------------------------- baseline


def readiness(conn: Connection, draft: dict, seen: an.Visibility) -> tuple[dict | None, list[str]]:
    """The analysis a baseline would come from, and what is missing for it."""
    row = an.latest(conn, draft["id"])
    if row is None:
        return None, ["no analysis yet"]
    missing = []
    if row["status"] != "succeeded":
        missing.append(f"the latest analysis is {row['status']}")
    elif an.stale(conn, row, draft):
        missing.append("the latest analysis is stale: analyse the current revision")
    else:
        c = an.counts(conn, row["id"])
        if c["unreviewed"]:
            missing.append(f"{c['unreviewed']} requirement(s) not reviewed")
        if c["requirements"] - c["rejected"] == 0:
            missing.append("no requirement left to approve")
        e, f = extracted_requirements.c, requirement_findings.c
        kept = conn.execute(
            select(e.n, e.anchors).where(e.analysis_id == row["id"], e.review != "rejected")
        ).all()
        open_ = conn.execute(
            select(f.n, f.anchors).where(f.analysis_id == row["id"], f.resolved.is_(False))
        ).all()
        hidden = [n for n, anchors in (*kept, *open_) if seen.show(anchors)[1]]
        if hidden:  # INPROOM-309: nobody approves what they cannot see
            missing.append(f"{len(hidden)} item(s) cite sources that are no longer visible; analyse again")
    if draft["status"] == "approved":
        missing.append("this revision is already approved")
    return row, missing


def _baseline(seen: an.Visibility, r: dict) -> dict[str, Any]:
    """The approved snapshot filtered for the reader now; the stored rows and their digest never change."""
    reqs, questions = ([shown(seen, x) for x in r[k]] for k in ("requirements", "open_questions"))
    for x in (*reqs, *questions):
        x["anchors"] = x.pop("citations")
    withheld = any(x["withheld"] for x in (*reqs, *questions))
    v = r | {"requirements": reqs, "open_questions": questions, "withheld": withheld}
    return Baseline(**{k: v[k] for k in Baseline.model_fields}).model_dump(mode="json")


@router.post(
    DRAFT + "/approve",
    response_model=Baseline,
    status_code=201,
    summary="Approve the reviewed, current analysis as the draft's baseline (If-Match: the draft version). "
    "Owners",
    responses={s: PROBLEM for s in (403, 404, 409, 412, 428)},
)
def approve(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    draft_id: uuid.UUID,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
):
    e, f = extracted_requirements.c, requirement_findings.c
    with tenant_session(principal.tenant_id) as conn:
        project, draft = _editable(conn, principal, request, project_id, draft_id, APPROVE)
        expected = _version(if_match, "draft")
        if draft["version"] != expected:
            raise precondition_failed(f"The draft was changed meanwhile; it is at version {draft['version']}")
        row, missing = readiness(conn, draft, an.Visibility(conn, principal.tenant_id, project))
        if missing or row is None:
            raise ApiError(409, "BASELINE_NOT_READY", "Not ready", "; ".join(missing), missing=missing)
        reqs = [
            {
                k: r[k]
                for k in ("n", "kind", "text", "original_text", "confidence", "source", "review", "anchors")
            }
            for r in conn.execute(
                select(extracted_requirements)
                .where(e.analysis_id == row["id"], e.review != "rejected")
                .order_by(e.n)
            ).mappings()
        ]
        questions = [
            {k: r[k] for k in ("n", "kind", "detail", "anchors", "requirements")}
            for r in conn.execute(
                select(requirement_findings)
                .where(f.analysis_id == row["id"], f.resolved.is_(False))
                .order_by(f.n)
            ).mappings()
        ]
        content = {
            "draft_id": str(draft_id),
            "revision": draft["revision"],
            "analysis_id": str(row["id"]),
            "requirements": reqs,
            "open_questions": questions,
        }
        digest = an.canonical_sha256(content)
        created = (
            conn.execute(
                insert(requirement_baselines)
                .values(
                    tenant_id=principal.tenant_id,
                    project_id=project_id,
                    draft_id=draft_id,
                    revision=draft["revision"],
                    analysis_id=row["id"],
                    requirements=reqs,
                    open_questions=questions,
                    sha256=digest,
                    approved_by=principal.user_id,
                )
                .returning(*requirement_baselines.c)
            )
            .mappings()
            .one()
        )
        conn.execute(
            update(requirement_drafts).where(requirement_drafts.c.id == draft_id).values(status="approved")
        )
        _record(
            conn,
            principal,
            request,
            "requirements.baseline.approved",
            project_id,
            str(draft_id),
            {
                "baseline_id": str(created["id"]),
                "revision": draft["revision"],
                "requirements": len(reqs),
                "open_questions": len(questions),
                "sha256": digest,
            },
        )
        return _baseline(an.Visibility(conn, principal.tenant_id, project), dict(created))


@router.get(
    DRAFT + "/baselines",
    response_model=list[Baseline],
    summary="The draft's approved baselines, newest first",
    responses={403: PROBLEM, 404: PROBLEM},
)
def list_baselines(request: Request, principal: CurrentPrincipal, project_id: uuid.UUID, draft_id: uuid.UUID):
    b = requirement_baselines.c
    with tenant_session(principal.tenant_id) as conn:
        project, _ = _readable(conn, principal, request, project_id, draft_id)
        rows = conn.execute(
            select(requirement_baselines)
            .where(b.draft_id == draft_id)
            .order_by(b.approved_at.desc(), b.id.desc())
        )
        seen = an.Visibility(conn, principal.tenant_id, project)
        return [_baseline(seen, dict(r)) for r in rows.mappings()]


@router.get(
    DRAFT + "/baseline",
    response_model=Baseline,
    summary="The draft's latest approved baseline",
    responses={403: PROBLEM, 404: PROBLEM},
)
def get_baseline(request: Request, principal: CurrentPrincipal, project_id: uuid.UUID, draft_id: uuid.UUID):
    b = requirement_baselines.c
    with tenant_session(principal.tenant_id) as conn:
        project, _ = _readable(conn, principal, request, project_id, draft_id)
        row = (
            conn.execute(
                select(requirement_baselines)
                .where(b.draft_id == draft_id)
                .order_by(b.approved_at.desc(), b.id.desc())
                .limit(1)
            )
            .mappings()
            .first()
        )
        if row is None:
            raise ApiError(404, "BASELINE_NOT_FOUND", "Not found", "This draft has no approved baseline")
        return _baseline(an.Visibility(conn, principal.tenant_id, project), dict(row))
