"""Readiness runs API (INPROOM-355 / story INPROOM-52, agreed 2026-12-28).

- `POST …/readiness/runs` (`project.requirements.edit`): analyse a sprint (`sprint_id`) or the backlog
  (`source_id`, `backlog: true`) of one of the project's Jira sources. An identical run already in flight (the
  same scope, queued, or running on the same story revisions) is returned instead of a new one. Queued as a
  `readiness` job (app/readiness/run.py); poll the run.
- `GET …/readiness/runs`, `GET …/readiness/runs/{run}` and `GET …/readiness/runs/{run}/stories`
  (`project.read`): the runs, newest first; one run's status and counts; its stories by status (review,
  clarification, ready), paged and filterable. A story withheld or gone since the run is only counted.
Nothing here writes to Jira.
"""

import base64
import json
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Header, Query, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import Connection, and_, case, desc, func, insert, or_, select, update

from app import audit
from app.api_errors import ApiError, conflict
from app.auth import CurrentPrincipal, Principal
from app.authz import authorize
from app.db import tenant_session
from app.db_schema import (
    jira_issue_facts,
    jira_sprint_reads,
    jira_sprints,
    project_jira_sources,
    readiness_findings,
    readiness_results,
    readiness_runs,
    sync_jobs,
)
from app.idempotency import request_fingerprint, run_idempotent
from app.readiness import run as rr
from app.sync import queue

router = APIRouter(tags=["readiness"])
PROBLEM = {"description": "problem+json"}
BASE = "/v1/projects/{project_id}/readiness"
Status = Literal["ready", "clarification", "review"]
RANK = {"review": 0, "clarification": 1, "ready": 2}
DEAD_JOB = ("FAILED", "DEAD")


class ReadinessRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sprint_id: uuid.UUID | None = None
    source_id: uuid.UUID | None = None
    backlog: bool = False


class ReadinessSprint(BaseModel):
    id: uuid.UUID
    name: str
    state: str


class ReadinessRunError(BaseModel):
    code: str
    message: str


class ReadinessRun(BaseModel):
    id: uuid.UUID
    source_id: uuid.UUID
    scope: Literal["sprint", "backlog"]
    sprint: ReadinessSprint | None
    status: Literal["queued", "running", "succeeded", "partial", "failed"]
    counts: dict[str, int]
    model: dict[str, Any]
    error: ReadinessRunError | None
    requested_by: str
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class ReadinessRunPage(BaseModel):
    items: list[ReadinessRun]
    next_cursor: str | None


class ReadinessFinding(BaseModel):
    n: int
    check: str
    kind: str
    leads_to: Literal["clarification", "review"]
    detail: str
    citations: list[dict[str, Any]]


class ReadinessStory(BaseModel):
    issue_id: str
    key: str
    summary: str
    status: Status
    revision_sha256: str | None
    checks: list[dict[str, Any]]
    findings: list[ReadinessFinding]
    dependencies: dict[str, Any]


class ReadinessStoryPage(BaseModel):
    items: list[ReadinessStory]
    next_cursor: str | None
    hidden: int  # stories of this run withheld or gone since it ran: counted, never shown


# ---------------------------------------------------------------- helpers


def _encode(*parts: Any) -> str:
    return base64.urlsafe_b64encode(json.dumps(parts, default=str).encode()).decode().rstrip("=")


def _decode(cursor: str, n: int) -> list[Any]:
    try:
        parts = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if not isinstance(parts, list) or len(parts) != n:
            raise ValueError("shape")
        return parts
    except (ValueError, TypeError) as exc:
        raise ApiError(400, "INVALID_CURSOR", "Bad request", "That cursor is not from this list") from exc


def _project_source(conn: Connection, project_id: uuid.UUID, source_id: uuid.UUID) -> dict[str, Any]:
    s = project_jira_sources.c
    row = (
        conn.execute(select(project_jira_sources).where(s.id == source_id, s.project_id == project_id))
        .mappings()
        .first()
    )
    if row is None:
        raise ApiError(404, "SOURCE_NOT_FOUND", "Not found", "No such Jira source in this project")
    return dict(row)


def _scope(conn: Connection, project_id: uuid.UUID, payload: ReadinessRunRequest) -> tuple[dict, dict | None]:
    """(source, sprint or None) the request names, both of this project."""
    if (payload.sprint_id is None) == (not payload.backlog):
        raise ApiError(
            422,
            "SCOPE_REQUIRED",
            "Unprocessable request",
            "Name a sprint (sprint_id), or the backlog of a source (source_id with backlog: true)",
        )
    if payload.sprint_id is not None:
        if payload.source_id is not None:
            raise ApiError(
                422, "SCOPE_REQUIRED", "Unprocessable request", "A sprint names its source: omit source_id"
            )
        sprint = rr.load_sprint(conn, payload.sprint_id)
        if sprint is None or sprint["project_id"] != project_id or sprint["deleted_at"] is not None:
            raise ApiError(
                404, "SPRINT_NOT_FOUND", "Not found", "No such sprint in this project's Jira source"
            )
        try:
            return _project_source(conn, project_id, sprint["source_id"]), sprint
        except ApiError as exc:
            raise ApiError(
                404, "SPRINT_NOT_FOUND", "Not found", "No such sprint in this project's Jira source"
            ) from exc
    if payload.source_id is None:
        raise ApiError(422, "SCOPE_REQUIRED", "Unprocessable request", "The backlog needs its source_id")
    return _project_source(conn, project_id, payload.source_id), None


def _job_state(conn: Connection, run_id: uuid.UUID) -> dict[str, Any] | None:
    j = sync_jobs.c
    row = conn.execute(
        select(j.status, j.last_error)
        .where(j.source_kind == "readiness", j.source_id == run_id)
        .order_by(desc(j.created_at))
        .limit(1)
    ).first()
    return {"status": row.status, "last_error": row.last_error} if row else None


def _dead_error(job: dict[str, Any] | None) -> dict[str, str] | None:
    """The run's job gave up (retries exhausted, or failed): what to tell the reader."""
    if job is None or job["status"] not in DEAD_JOB:
        return None
    code = (job["last_error"] or {}).get("code") or "INTERNAL_ERROR"
    return {"code": code, "message": "The analysis stopped after repeated errors. Analyse again"}


def _effective(conn: Connection, run: dict[str, Any]) -> dict[str, Any]:
    if run["status"] in rr.ACTIVE:
        error = _dead_error(_job_state(conn, run["id"]))
        if error is not None:
            return run | {"status": "failed", "error": error}
    return run


def _sprints(conn: Connection, ids: list[uuid.UUID]) -> dict[uuid.UUID, ReadinessSprint]:
    if not ids:
        return {}
    s = jira_sprints.c
    rows = conn.execute(select(s.id, s.name, s.state).where(s.id.in_(ids)))
    return {r.id: ReadinessSprint(id=r.id, name=r.name, state=r.state) for r in rows}


def _out(run: dict[str, Any], sprints: dict[uuid.UUID, ReadinessSprint]) -> dict[str, Any]:
    return ReadinessRun(
        id=run["id"],
        source_id=run["source_id"],
        scope=run["scope"],
        sprint=sprints.get(run["sprint_id"]) if run["sprint_id"] else None,
        status=run["status"],
        counts=run["counts"] or {},
        model=run["model"] or {},
        error=ReadinessRunError(**run["error"]) if run["error"] else None,
        requested_by=run["requested_by"],
        created_at=run["created_at"],
        started_at=run["started_at"],
        finished_at=run["finished_at"],
    ).model_dump(mode="json")


def _record(conn, principal: Principal, request: Request, action: str, run: dict[str, Any]) -> None:
    audit.record(
        conn,
        principal,
        action,
        "readiness_run",
        str(run["id"]),
        trace_id=request.headers.get("x-request-id"),
        payload={
            "source_id": str(run["source_id"]),
            "scope": run["scope"],
            "sprint_id": str(run["sprint_id"]) if run["sprint_id"] else None,
        },
        project_id=run["project_id"],
    )


def _load_run(conn: Connection, project_id: uuid.UUID, run_id: uuid.UUID) -> dict[str, Any]:
    r = readiness_runs.c
    row = (
        conn.execute(
            select(readiness_runs)
            .join(project_jira_sources, project_jira_sources.c.id == r.source_id)
            .where(
                r.id == run_id, r.project_id == project_id, project_jira_sources.c.project_id == project_id
            )
        )
        .mappings()
        .first()
    )
    if row is None:  # unknown, another project's, or its source was removed
        raise ApiError(404, "RUN_NOT_FOUND", "Not found", "No such readiness run in this project")
    return _effective(conn, dict(row))


# ---------------------------------------------------------------- routes


@router.post(
    BASE + "/runs",
    response_model=ReadinessRun,
    status_code=202,
    summary="Analyse the readiness of a sprint's or the backlog's stories (queued: poll the run)",
    responses={s: PROBLEM for s in (403, 404, 409, 422)},
)
def queue_run(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    payload: Annotated[ReadinessRunRequest, Body()],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    def handler(conn: Connection) -> tuple[int, dict[str, Any]]:
        access = authorize(conn, principal, request, rr.RUN, project_id, lock="no_key")
        if access.project["status"] == "ARCHIVED":
            raise conflict("PROJECT_ARCHIVED", "Archived projects are read-only; restore the project first")
        source, sprint = _scope(conn, project_id, payload)
        built = conn.execute(
            select(jira_sprint_reads.c.links_full_at).where(jira_sprint_reads.c.source_id == source["id"])
        ).scalar()
        if built is None:
            raise conflict(
                "FACTS_NOT_BUILT",
                "This source's issue links are not synced yet: run a full sync (Refresh now on the sprint "
                "board), then analyse",
            )
        r = readiness_runs.c
        scope = "sprint" if sprint else "backlog"
        same = [r.source_id == source["id"], r.scope == scope, r.status.in_(rr.ACTIVE)]
        same.append(r.sprint_id == sprint["id"] if sprint else r.sprint_id.is_(None))
        sprints = _sprints(conn, [sprint["id"]] if sprint else [])
        for active in conn.execute(select(readiness_runs).where(*same).with_for_update()).mappings():
            active = dict(active)
            error = _dead_error(_job_state(conn, active["id"]))
            if error is not None:  # its job gave up: settle it, and queue a new one
                conn.execute(
                    update(readiness_runs)
                    .where(r.id == active["id"])
                    .values(status="failed", error=error, finished_at=func.now())
                )
                continue
            if active["status"] == "queued":
                return 202, _out(active, sprints)
            stories, _ = rr.scope_rows(conn, source["id"], sprint)
            if active["fingerprint"] == rr.fingerprint(rr.pin(conn, project_id, source["id"], stories)):
                return 202, _out(active, sprints)
        row = dict(
            conn.execute(
                insert(readiness_runs)
                .values(
                    tenant_id=principal.tenant_id,
                    project_id=project_id,
                    source_id=source["id"],
                    scope=scope,
                    sprint_id=sprint["id"] if sprint else None,
                    requested_by=principal.user_id,
                    requester_roles=sorted(principal.roles),
                )
                .returning(*readiness_runs.c)
            )
            .mappings()
            .one()
        )
        queue.enqueue(conn, principal.tenant_id, project_id, "readiness", row["id"], "manual")
        _record(conn, principal, request, "readiness.run.queued", row)
        return 202, _out(row, sprints)

    path = f"{BASE.format(project_id=project_id)}/runs"
    fingerprint = request_fingerprint("POST", path, payload.model_dump(mode="json"))
    return run_idempotent(principal.tenant_id, idempotency_key, fingerprint, handler)


@router.get(
    BASE + "/runs",
    response_model=ReadinessRunPage,
    summary="The project's readiness runs, newest first (paged)",
    responses={s: PROBLEM for s in (400, 403, 404, 422)},
)
def list_runs(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> ReadinessRunPage:
    with tenant_session(principal.tenant_id, consistent=True) as conn:
        authorize(conn, principal, request, "project.read", project_id)
        r = readiness_runs.c
        query = (
            select(readiness_runs)
            .join(project_jira_sources, project_jira_sources.c.id == r.source_id)
            .where(r.project_id == project_id, project_jira_sources.c.project_id == project_id)
        )
        if cursor:
            at, rid = _decode(cursor, 2)
            try:
                at, rid = datetime.fromisoformat(at), uuid.UUID(rid)
            except (ValueError, TypeError) as exc:
                raise ApiError(
                    400, "INVALID_CURSOR", "Bad request", "That cursor is not from this list"
                ) from exc
            query = query.where(or_(r.created_at < at, and_(r.created_at == at, r.id < rid)))
        rows = [
            _effective(conn, dict(x))
            for x in conn.execute(query.order_by(desc(r.created_at), desc(r.id)).limit(limit + 1)).mappings()
        ]
        more = len(rows) > limit
        rows = rows[:limit]
        sprints = _sprints(conn, [x["sprint_id"] for x in rows if x["sprint_id"]])
        return ReadinessRunPage(
            items=[ReadinessRun(**_out(x, sprints)) for x in rows],
            next_cursor=_encode(rows[-1]["created_at"].isoformat(), str(rows[-1]["id"])) if more else None,
        )


@router.get(
    BASE + "/runs/{run_id}",
    response_model=ReadinessRun,
    summary="One readiness run: status, counts and what was not checked",
    responses={s: PROBLEM for s in (403, 404)},
)
def get_run(
    request: Request, principal: CurrentPrincipal, project_id: uuid.UUID, run_id: uuid.UUID
) -> ReadinessRun:
    with tenant_session(principal.tenant_id, consistent=True) as conn:
        authorize(conn, principal, request, "project.read", project_id)
        run = _load_run(conn, project_id, run_id)
        return ReadinessRun(**_out(run, _sprints(conn, [run["sprint_id"]] if run["sprint_id"] else [])))


@router.get(
    BASE + "/runs/{run_id}/stories",
    response_model=ReadinessStoryPage,
    summary="A run's stories by status (review, clarification, ready), then key: filtered and paged",
    responses={s: PROBLEM for s in (400, 403, 404, 422)},
)
def run_stories(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    run_id: uuid.UUID,
    status: Status | None = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> ReadinessStoryPage:
    with tenant_session(principal.tenant_id, consistent=True) as conn:
        authorize(conn, principal, request, "project.read", project_id)
        run = _load_run(conn, project_id, run_id)
        r, f = readiness_results.c, jira_issue_facts.c
        visible = (
            select(f.issue_id).where(f.source_id == run["source_id"], f.withheld.is_(False)).scalar_subquery()
        )
        rank = case(*((r.status == s, n) for s, n in RANK.items()), else_=3)
        base = [r.run_id == run["id"]]
        shown = and_(*base, r.issue_id.in_(visible))
        hidden = conn.execute(select(func.count()).where(*base, ~r.issue_id.in_(visible))).scalar_one()
        query = select(readiness_results, rank.label("rank")).where(shown)
        if status is not None:
            query = query.where(r.status == status)
        if cursor:
            at_rank, at_key = _decode(cursor, 2)
            if not isinstance(at_rank, int) or not isinstance(at_key, str):
                raise ApiError(400, "INVALID_CURSOR", "Bad request", "That cursor is not from this list")
            query = query.where(or_(rank > at_rank, and_(rank == at_rank, r.key > at_key)))
        rows = [dict(x) for x in conn.execute(query.order_by(rank, r.key).limit(limit + 1)).mappings()]
        more = len(rows) > limit
        rows = rows[:limit]
        found: dict[uuid.UUID, list[ReadinessFinding]] = {x["id"]: [] for x in rows}
        if rows:
            fn = readiness_findings.c
            for x in conn.execute(
                select(readiness_findings).where(fn.result_id.in_(list(found))).order_by(fn.result_id, fn.n)
            ).mappings():
                found[x["result_id"]].append(
                    ReadinessFinding(
                        n=x["n"],
                        check=x["check"],
                        kind=x["kind"],
                        leads_to=x["leads_to"],
                        detail=x["detail"],
                        citations=x["citations"],
                    )
                )
        return ReadinessStoryPage(
            items=[
                ReadinessStory(
                    issue_id=x["issue_id"],
                    key=x["key"],
                    summary=x["summary"],
                    status=x["status"],
                    revision_sha256=x["revision_sha256"],
                    checks=x["checks"],
                    findings=found[x["id"]],
                    dependencies=x["dependencies"],
                )
                for x in rows
            ],
            next_cursor=_encode(rows[-1]["rank"], rows[-1]["key"]) if more else None,
            hidden=hidden,
        )
