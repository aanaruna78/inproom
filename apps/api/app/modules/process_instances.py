"""Process instance API (INPROOM-281 / story INPROOM-42).

People start the project's pinned process versions and move them; project admins hold, resume, cancel,
settle and migrate them. Every POST needs an Idempotency-Key: the change and its replayable response commit
together. The rules live in app.processes.runtime; this module authorizes, then calls it under the instance
row lock.

Permissions (agreed 2026-12-05):
- start: process.execute;
- read, evidence, events, votes: project access. The stage decides who acts: its roles, the approvers of
  its scope (`approval.decide`), or a project admin. Refusals are audited;
- hold, resume, cancel, settle, migrate: project.settings.update (project admins).
"""

import uuid
from datetime import datetime
from typing import Annotated, Any, ClassVar, Literal

from fastapi import APIRouter, Body, Header, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Connection, select

from app.api_errors import ApiError, conflict
from app.auth import CurrentPrincipal, Principal
from app.authz import authorize
from app.db import tenant_session
from app.db_schema import process_instances
from app.idempotency import request_fingerprint, run_idempotent
from app.modules.settings import PROCESS_KEY
from app.pagination import MAX_LIMIT, Page, apply_keyset, next_cursor
from app.processes import approvals, proposals, runtime

router = APIRouter(tags=["process-instances"])
PROBLEM = {"description": "problem+json"}
BASE = "/v1/projects/{project_id}/process-instances"
ONE = BASE + "/{instance_id}"


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Proposals report these with their own code (PROPOSAL_INVALID) when they are submitted.
    _storable_checked_later: ClassVar[bool] = False

    @model_validator(mode="after")
    def _storable(self) -> "_In":
        """PostgreSQL stores no NUL character and no non-finite number: refuse them as a 422, not a 500."""
        if not self._storable_checked_later:
            for name in type(self).model_fields:
                if errors := proposals.unstorable(getattr(self, name), name):
                    raise ValueError(f"{errors[0]['path']}: {errors[0]['message']}")
        return self


class StartIn(_In):
    process: str = Field(
        pattern=PROCESS_KEY, description="A process the project pins; its pinned version runs"
    )
    title: str = Field(min_length=1, max_length=200)
    inputs: dict[str, dict[str, Any]] = Field(
        default_factory=dict, description="Per agent stage id, that stage's task input"
    )


class EvidenceIn(_In):
    kind: str = Field(min_length=1, max_length=40, description="An evidence kind from the catalogue")
    ref: str = Field(min_length=1, max_length=500, description="What it is: a link, a key, a revision")
    expected_entry: int | None = Field(default=None, ge=1)


class EventIn(_In):
    outcome: Literal["done", "rejected"]
    expected_entry: int = Field(ge=1, description="The stage entry you acted on")


class VoteIn(_In):
    decision: Literal["approve", "reject"]
    expected_entry: int = Field(ge=1)
    proposal_version: int = Field(ge=1, description="The proposal version you reviewed (INPROOM-286)")
    proposal_sha256: str = Field(pattern=r"^[0-9a-f]{64}$", description="Its SHA-256, as you reviewed it")
    comment: str | None = Field(default=None, max_length=1000)


class ReasonIn(_In):
    reason: str = Field(min_length=1, max_length=500)


class SettleIn(ReasonIn):
    decision: Literal["send_again", "fail"]


class MigrateIn(_In):
    process: str = Field(pattern=PROCESS_KEY)
    instance_ids: list[uuid.UUID] | None = Field(default=None, min_length=1, max_length=500)
    all: bool = False

    @model_validator(mode="after")
    def _one(self) -> "MigrateIn":
        if (self.instance_ids is None) == (not self.all):
            raise ValueError("send either instance_ids or all: true")
        return self


EntryQuery = Annotated[
    int | None,
    Query(ge=1, description="The stage entry (each numbers its versions from 1); the current one by default"),
]


class ProposalIn(_In):
    _storable_checked_later: ClassVar[bool] = True
    summary: str = Field(min_length=1, max_length=500, description="What is proposed, in a line or two")
    body: dict[str, Any] | list[Any] = Field(
        description="The draft or diff to approve, as JSON (256 KB at most)"
    )
    target: dict[str, Any] | None = Field(
        default=None, description="Where it would be applied, for example a Jira project or a Confluence page"
    )
    sources: list[uuid.UUID] = Field(
        default_factory=list,
        max_length=proposals.MAX_SOURCES,
        description="Source objects it is based on; each is pinned to its current revision",
    )
    expected_entry: int = Field(ge=1, description="The approval stage entry you propose to")


class PinnedSource(BaseModel):
    object_id: uuid.UUID
    revision_id: uuid.UUID


class ApprovalVote(BaseModel):
    voter: str
    decision: str
    comment: str | None
    at: datetime
    expires_at: datetime | None
    fresh: bool
    reasons: list[str]


class Approval(BaseModel):
    status: Literal["pending", "approved", "stale", "rejected", "superseded"]
    reasons: list[str]
    approvals: list[str] = Field(description="Who approved this version and still counts")
    needed: int
    votes: list[ApprovalVote]


class ProposalOut(BaseModel):
    version: int
    stage: str
    entry: int
    process_version: int = Field(description="The definition version whose approval policy applies to it")
    summary: str
    body: dict[str, Any] | list[Any]
    target: dict[str, Any] | None
    sources: list[PinnedSource]
    sha256: str
    proposer: str
    at: datetime
    approval: Approval


class InstanceOut(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    process: str
    title: str
    stage: str
    entry: int
    status: Literal["active", "held", "completed", "failed", "cancelled"]
    attempt: int
    hold: dict[str, Any] | None
    due_at: datetime | None
    started_by: str
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None


class Step(BaseModel):
    kind: str
    entry: int
    from_stage: str | None
    to_stage: str
    outcome: str | None
    status: str
    attempt: int
    actor: str
    system: bool
    evidence: list[dict[str, str]]
    detail: dict[str, Any]
    at: datetime


class EvidenceOut(BaseModel):
    kind: str
    ref: str
    added_by: str


class VoteOut(BaseModel):
    voter: str
    decision: str
    comment: str | None
    at: datetime


class EffectOut(BaseModel):
    key: str
    entry: int
    attempt: int
    action: str
    repeatable: bool
    status: str
    sends: int
    created_at: datetime
    finished_at: datetime | None


class InstanceDetail(InstanceOut):
    inputs: dict[str, Any]
    evidence: list[EvidenceOut]
    votes: list[VoteOut]
    steps: list[Step]
    effects: list[EffectOut]


class MigrationResult(BaseModel):
    id: uuid.UUID
    result: Literal["migrated", "unchanged", "refused", "not_found"]
    from_process: str | None = None
    to_process: str | None = None
    detail: str | None = None
    stage: str | None = None


def _out(row: dict[str, Any]) -> dict[str, Any]:
    out = InstanceOut(process=f"{row['process_key']}@{row['process_version']}", **row)
    return out.model_dump(mode="json")


def _detail(conn: Connection, row: dict[str, Any]) -> dict[str, Any]:
    body = InstanceDetail(
        process=f"{row['process_key']}@{row['process_version']}",
        evidence=runtime.evidence(conn, row),
        votes=runtime.votes(conn, row),
        steps=runtime.journal(conn, row["id"]),
        effects=runtime.effects(conn, row["id"]),
        **row,
    )
    return body.model_dump(mode="json")


def _proposal(conn: Connection, row: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    stage = approvals.policy_stage(conn, row, p)
    return ProposalOut(**p, approval=approvals.assess(conn, row, stage, p)).model_dump(mode="json")


def _key(idempotency_key: str | None) -> str:
    if not idempotency_key:
        raise ApiError(400, "IDEMPOTENCY_KEY_REQUIRED", "Idempotency-Key required", "Send an Idempotency-Key")
    return idempotency_key


def _actor(principal: Principal, request: Request, member_roles: frozenset[str]) -> runtime.Actor:
    return runtime.Actor(principal, member_roles, getattr(request.state, "trace_id", None))


def reserved_refused(row: dict[str, Any]) -> dict[str, Any]:
    """An instance of a reserved built-in (INPROOM-323) is driven only by its feature's routes: the generic
    routes read it but never change it."""
    from app.processes.builtin import RESERVED

    if row["process_key"] in RESERVED:
        raise conflict(
            "PROCESS_RESERVED",
            f"{row['process_key']} instances are changed only through their feature (the Breakdown review)",
        )
    return row


def _on_instance(
    request: Request,
    principal: Principal,
    project_id: uuid.UUID,
    instance_id: uuid.UUID,
    permission: str,
    idempotency_key: str | None,
    body: BaseModel | None,
    change: Any,
) -> JSONResponse:
    """Authorize, lock the instance, apply `change(conn, actor, row)`, and answer with the instance."""
    payload = body.model_dump(mode="json") if body is not None else None
    fingerprint = request_fingerprint("POST", request.url.path, [principal.user_id, payload])

    def handle(conn: Connection) -> tuple[int, dict[str, Any]]:
        access = authorize(conn, principal, request, permission, project_id)
        row = reserved_refused(runtime.load(conn, project_id, instance_id, lock=True))
        out = change(conn, _actor(principal, request, access.member_roles), row)
        return 200, _out(out)

    return run_idempotent(principal.tenant_id, _key(idempotency_key), fingerprint, handle)


@router.post(
    BASE,
    status_code=201,
    response_model=InstanceOut,
    summary="Start the project's pinned version of a process. Requires Idempotency-Key",
    responses={s: PROBLEM for s in (400, 403, 404, 409, 422)},
)
def start_instance(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    payload: Annotated[StartIn, Body()],
    idempotency_key: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    fingerprint = request_fingerprint("POST", request.url.path, [principal.user_id, payload.model_dump()])

    def handle(conn: Connection) -> tuple[int, dict[str, Any]]:
        access = authorize(conn, principal, request, "process.execute", project_id)
        if access.project["status"] == "ARCHIVED":
            raise ApiError(409, "PROJECT_ARCHIVED", "Conflict", "Archived projects are read-only")
        actor = _actor(principal, request, access.member_roles)
        row = runtime.start(conn, actor, access.project, payload.process, payload.title, payload.inputs)
        return 201, _out(row)

    return run_idempotent(principal.tenant_id, _key(idempotency_key), fingerprint, handle)


@router.get(
    BASE,
    response_model=Page[InstanceOut],
    summary="The project's process instances, oldest first",
    responses={s: PROBLEM for s in (400, 404)},
)
def list_instances(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    process: Annotated[str | None, Query(pattern=PROCESS_KEY)] = None,
    status: Annotated[Literal["active", "held", "completed", "failed", "cancelled"] | None, Query()] = None,
    stage: Annotated[str | None, Query(max_length=40)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    p = process_instances.c
    with tenant_session(principal.tenant_id) as conn:
        authorize(conn, principal, request, "project.read", project_id)
        stmt = select(process_instances).where(p.project_id == project_id)
        for column, value in ((p.process_key, process), (p.status, status), (p.stage, stage)):
            if value is not None:
                stmt = stmt.where(column == value)
        rows = [
            dict(r) for r in conn.execute(apply_keyset(stmt, p.created_at, p.id, cursor, limit)).mappings()
        ]
    page, after = next_cursor(rows, limit)
    return {"items": [_out(r) for r in page], "next_cursor": after}


@router.get(
    ONE,
    response_model=InstanceDetail,
    summary="An instance with its journal, current evidence and votes, and its actions (no results)",
    responses={404: PROBLEM},
)
def get_instance(
    request: Request, principal: CurrentPrincipal, project_id: uuid.UUID, instance_id: uuid.UUID
) -> dict[str, Any]:
    with tenant_session(principal.tenant_id) as conn:
        authorize(conn, principal, request, "project.read", project_id)
        return _detail(conn, runtime.load(conn, project_id, instance_id))


@router.post(
    ONE + "/evidence",
    response_model=InstanceOut,
    summary="Attach evidence to the current stage entry (the stage's roles). Requires Idempotency-Key",
    responses={s: PROBLEM for s in (400, 403, 404, 409, 422)},
)
def add_evidence(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    instance_id: uuid.UUID,
    payload: Annotated[EvidenceIn, Body()],
    idempotency_key: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    def change(conn, actor, row):
        return runtime.add_evidence(conn, actor, row, payload.kind, payload.ref, payload.expected_entry)

    return _on_instance(
        request, principal, project_id, instance_id, "project.read", idempotency_key, payload, change
    )


@router.post(
    ONE + "/events",
    response_model=InstanceOut,
    summary="End a human stage with done or rejected (the stage's roles). Requires Idempotency-Key",
    responses={s: PROBLEM for s in (400, 403, 404, 409, 422)},
)
def end_stage(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    instance_id: uuid.UUID,
    payload: Annotated[EventIn, Body()],
    idempotency_key: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    def change(conn, actor, row):
        return runtime.end_stage(conn, actor, row, payload.outcome, payload.expected_entry)

    return _on_instance(
        request, principal, project_id, instance_id, "project.read", idempotency_key, payload, change
    )


@router.post(
    ONE + "/votes",
    response_model=InstanceOut,
    summary="Approve or reject an approval stage (approval.decide for its scope). Requires Idempotency-Key",
    responses={s: PROBLEM for s in (400, 403, 404, 409, 422)},
)
def vote(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    instance_id: uuid.UUID,
    payload: Annotated[VoteIn, Body()],
    idempotency_key: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    def change(conn, actor, row):
        return runtime.vote(
            conn,
            actor,
            row,
            payload.decision,
            payload.expected_entry,
            payload.comment,
            proposal_version=payload.proposal_version,
            proposal_sha256=payload.proposal_sha256,
        )

    return _on_instance(
        request, principal, project_id, instance_id, "project.read", idempotency_key, payload, change
    )


# ---------------------------------------------------------------- proposals (INPROOM-285 / story INPROOM-43)


@router.post(
    ONE + "/proposals",
    status_code=201,
    response_model=ProposalOut,
    summary=(
        "Submit the next proposal version to the current approval stage (its proposer or a project admin). "
        "The same content as the latest version answers 200 with it. Requires Idempotency-Key"
    ),
    responses={200: {"model": ProposalOut}} | {s: PROBLEM for s in (400, 403, 404, 409, 422)},
)
def submit_proposal(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    instance_id: uuid.UUID,
    payload: Annotated[ProposalIn, Body()],
    idempotency_key: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    fingerprint = request_fingerprint(
        "POST", request.url.path, [principal.user_id, payload.model_dump(mode="json")]
    )

    def handle(conn: Connection) -> tuple[int, dict[str, Any]]:
        access = authorize(conn, principal, request, "project.read", project_id)
        row = reserved_refused(runtime.load(conn, project_id, instance_id, lock=True))
        out, created = proposals.submit(
            conn,
            _actor(principal, request, access.member_roles),
            row,
            summary=payload.summary,
            body=payload.body,
            target=payload.target,
            source_ids=payload.sources,
            expected_entry=payload.expected_entry,
        )
        return (201 if created else 200), _proposal(conn, row, out)

    return run_idempotent(principal.tenant_id, _key(idempotency_key), fingerprint, handle)


@router.get(
    ONE + "/proposals",
    response_model=list[ProposalOut],
    summary=(
        "The proposal versions of a stage entry, oldest first: the current entry, or `entry` for an earlier "
        "one (for example the entry an approval moved on from)"
    ),
    responses={404: PROBLEM},
)
def list_proposals(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    instance_id: uuid.UUID,
    entry: EntryQuery = None,
) -> list[dict[str, Any]]:
    with tenant_session(principal.tenant_id) as conn:
        authorize(conn, principal, request, "project.read", project_id)
        row = runtime.load(conn, project_id, instance_id)
        return [_proposal(conn, row, p) for p in proposals.versions(conn, row, entry)]


@router.get(
    ONE + "/proposals/{version}",
    response_model=ProposalOut,
    summary="One proposal version, with its approval now: of the current stage entry, or of `entry`",
    responses={404: PROBLEM},
)
def get_proposal(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    instance_id: uuid.UUID,
    version: Annotated[int, Path(ge=1)],
    entry: EntryQuery = None,
) -> dict[str, Any]:
    with tenant_session(principal.tenant_id) as conn:
        authorize(conn, principal, request, "project.read", project_id)
        row = runtime.load(conn, project_id, instance_id)
        return _proposal(conn, row, proposals.get(conn, row, version, entry))


def _admin_route(action: str, summary: str, body_type: type[BaseModel], call: Any) -> None:
    def route(
        request: Request,
        principal: CurrentPrincipal,
        project_id: uuid.UUID,
        instance_id: uuid.UUID,
        payload: Annotated[body_type, Body()],  # type: ignore[valid-type]
        idempotency_key: Annotated[str | None, Header()] = None,
    ) -> JSONResponse:
        return _on_instance(
            request,
            principal,
            project_id,
            instance_id,
            "project.settings.update",
            idempotency_key,
            payload,
            lambda conn, actor, row: call(conn, actor, row, payload),
        )

    route.__name__ = f"{action}_instance"
    router.post(
        ONE + f"/{action}",
        response_model=InstanceOut,
        summary=summary + " (project admins). Requires Idempotency-Key",
        responses={s: PROBLEM for s in (400, 403, 404, 409, 422)},
    )(route)


_admin_route(
    "hold",
    "Hold an active instance: no agent step runs and no timer fires",
    ReasonIn,
    lambda conn, actor, row, p: runtime.hold(conn, actor, row, runtime.HELD_BY_ADMIN, p.reason),
)
_admin_route(
    "resume",
    "Resume a held instance",
    ReasonIn,
    lambda conn, actor, row, p: runtime.resume(conn, actor, row, p.reason),
)
_admin_route(
    "cancel",
    "Cancel an active or held instance; final",
    ReasonIn,
    lambda conn, actor, row, p: runtime.cancel(conn, actor, row, p.reason),
)
_admin_route(
    "settle",
    "Settle an action whose result is unknown: send it again, or treat it as failed",
    SettleIn,
    lambda conn, actor, row, p: runtime.settle(conn, actor, row, p.decision, p.reason),
)


@router.post(
    BASE + "/migrate",
    response_model=list[MigrationResult],
    summary="Move running instances to the pinned version along the stage mappings (project admins). "
    "Requires Idempotency-Key",
    responses={s: PROBLEM for s in (400, 403, 404, 422)},
)
def migrate_instances(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    payload: Annotated[MigrateIn, Body()],
    idempotency_key: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    fingerprint = request_fingerprint(
        "POST", request.url.path, [principal.user_id, payload.model_dump(mode="json")]
    )

    def handle(conn: Connection) -> tuple[int, Any]:
        access = authorize(conn, principal, request, "project.settings.update", project_id)
        actor = _actor(principal, request, access.member_roles)
        ids = None if payload.all else payload.instance_ids
        results = runtime.migrate_instances(conn, actor, access.project, payload.process, ids)
        return 200, [MigrationResult(**r).model_dump(mode="json") for r in results]

    return run_idempotent(principal.tenant_id, _key(idempotency_key), fingerprint, handle)
