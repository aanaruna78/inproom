"""The sprint board API (INPROOM-352 / story INPROOM-51, agreed 2026-12-21).

Read-only views of what the Jira sync keeps (INPROOM-351), never Jira itself, so the board opens when Jira is
down and says how fresh it is:
- `GET …/sprints`: the project's Jira boards and their sprints, with each board's default sprint (the newest
  started active one, else the next future one, else the last closed one), and each source's freshness;
- `GET …/sprints/{sprint}`: one sprint's summary: freshness and the last sprint read, counts and raw statuses
  per category, allocation per assignee (with Unassigned) and per team when the source maps Team, carry-over,
  and what the reader cannot see, as counts with a reason (withheld by security level, in the sprint but
  outside this project's Jira source, not synced yet);
- `GET …/sprints/{sprint}/issues`: the sprint's issues, filtered and paged.

A withheld issue is only ever counted. Each request uses a fixed number of queries.
Permissions: `project.read`.
"""

import base64
import json
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel
from sqlalchemy import BigInteger, Connection, and_, case, cast, or_, select

from app.api_errors import ApiError
from app.auth import CurrentPrincipal
from app.authz import authorize
from app.db import tenant_session
from app.db_schema import (
    jira_issue_facts,
    jira_sprint_reads,
    jira_sprints,
    project_jira_sources,
    source_sync_state,
)
from app.modules.sync_status import _sources
from app.sync.errors import explain
from app.sync.freshness import freshness

router = APIRouter(tags=["sprints"])
PROBLEM = {"description": "problem+json"}
BASE = "/v1/projects/{project_id}/sprints"
CATEGORIES = ("todo", "in_progress", "done")
Category = Literal["todo", "in_progress", "done"]


class Sprint(BaseModel):
    id: uuid.UUID
    jira_sprint_id: str
    name: str
    state: Literal["future", "active", "closed"]
    goal: str | None
    start_at: datetime | None
    end_at: datetime | None
    complete_at: datetime | None


class Board(BaseModel):
    source_id: uuid.UUID
    jira_key: str
    id: str
    name: str
    sprints: list[Sprint]  # active (newest start first), future (soonest first), closed (newest first)
    default_sprint_id: uuid.UUID | None


class SprintRead(BaseModel):
    read_at: datetime | None
    error: dict[str, Any] | None  # code, message, and the title / explanation / action of the code


class SourceFreshness(BaseModel):
    source_id: uuid.UUID
    jira_key: str
    health: Literal["fresh", "stale", "failing", "never", "excluded", "paused"]
    data_as_of: datetime | None
    next_due_at: datetime | None
    sprint_read: SprintRead
    facts_ready: bool  # a full sync has built the issue facts since INPROOM-351 (else: refresh with full)


class SprintList(BaseModel):
    sources: list[SourceFreshness]
    boards: list[Board]


class Tally(BaseModel):
    issues: int = 0
    points: float = 0
    unestimated: int = 0


class Load(BaseModel):
    """Issues and points, in total and by status category."""

    total: Tally
    by_category: dict[Category, Tally]


class Person(Load):
    assignee_id: str | None  # None: Unassigned
    name: str


class Team(Load):
    team: str | None  # None: no team
    name: str


class Status(BaseModel):
    category: Category
    name: str
    issues: int


class Hidden(BaseModel):
    withheld: int  # by the source's security policy
    outside_source: int | None  # in the sprint, in another Jira project; None: not read for closed sprints
    not_synced: int | None  # in the sprint in Jira, not synced yet; None: not read for closed sprints


class SprintBoard(BaseModel):
    sprint: Sprint
    board_id: str
    board_name: str
    source: SourceFreshness
    issues_read_at: datetime | None  # when the sprint's issue list was last read from Jira
    totals: Load
    statuses: list[Status]
    assignees: list[Person]  # people by name, then Unassigned last
    teams: list[Team] | None  # None: the source maps no Team field
    carried_over: int
    hidden: Hidden


class Issue(BaseModel):
    issue_id: str
    key: str
    issue_type: str | None
    parent_key: str | None
    status: str | None
    category: Category
    assignee_id: str | None
    assignee_name: str | None
    points: float | None
    team: str | None
    carried_over_from: list[str]  # names of earlier closed sprints of the same board it was in


class IssuePage(BaseModel):
    items: list[Issue]
    next_cursor: str | None


# ---------------------------------------------------------------- reads


def _freshness(
    conn: Connection, tenant: uuid.UUID, project_id: uuid.UUID
) -> dict[uuid.UUID, SourceFreshness]:
    selected = [s for s in _sources(conn, tenant, project_id) if s["kind"] == "jira"]
    ids = [s["source_id"] for s in selected]
    states = {
        r["source_id"]: dict(r)
        for r in conn.execute(
            select(source_sync_state).where(
                source_sync_state.c.project_id == project_id,
                source_sync_state.c.source_kind == "jira",
                source_sync_state.c.source_id.in_(ids),
            )
        ).mappings()
    }
    reads = {
        r["source_id"]: dict(r)
        for r in conn.execute(
            select(jira_sprint_reads).where(jira_sprint_reads.c.source_id.in_(ids))
        ).mappings()
    }
    out = {}
    for s in selected:
        state, read = states.get(s["source_id"], {}), reads.get(s["source_id"], {})
        code = read.get("error_code")
        error = {"code": code, "message": read.get("error_message")} | (explain(code) or {}) if code else None
        out[s["source_id"]] = SourceFreshness(
            source_id=s["source_id"],
            jira_key=s["name"],
            health=freshness(s["source_status"], s["pause_cause"], s["connection_status"], state),
            data_as_of=state.get("last_success_at"),
            next_due_at=state.get("next_due_at"),
            sprint_read=SprintRead(read_at=read.get("read_at"), error=error),
            facts_ready=read.get("facts_full_at") is not None,
        )
    return out


def _sprint(row: dict[str, Any]) -> Sprint:
    return Sprint(
        id=row["id"],
        jira_sprint_id=row["sprint_id"],
        name=row["name"],
        state=row["state"],
        goal=row["goal"],
        start_at=row["start_at"],
        end_at=row["end_at"],
        complete_at=row["complete_at"],
    )


def _ordered(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def ts(value: datetime | None) -> float:
        return value.timestamp() if value else 0.0

    active = sorted((r for r in rows if r["state"] == "active"), key=lambda r: -ts(r["start_at"]))
    future = sorted(
        (r for r in rows if r["state"] == "future"),
        key=lambda r: (r["start_at"] is None, ts(r["start_at"]), int(r["sprint_id"])),  # soonest first
    )
    closed = sorted(
        (r for r in rows if r["state"] == "closed"),
        key=lambda r: -ts(r["complete_at"] or r["end_at"] or r["start_at"]),
    )
    return active + future + closed


def _load_sprint(
    conn: Connection, project_id: uuid.UUID, sprint_id: uuid.UUID, sources: dict[uuid.UUID, SourceFreshness]
) -> dict[str, Any]:
    row = (
        conn.execute(
            select(jira_sprints).where(
                jira_sprints.c.id == sprint_id,
                jira_sprints.c.project_id == project_id,
                jira_sprints.c.deleted_at.is_(None),
            )
        )
        .mappings()
        .first()
    )
    if row is None or row["source_id"] not in sources:  # unknown, another project's, gone, or source removed
        raise ApiError(404, "SPRINT_NOT_FOUND", "Not found", "No such sprint in this project's Jira source")
    return dict(row)


def _earlier(conn: Connection, sprint: dict[str, Any]) -> dict[str, str]:
    """Closed sprints of the same board that started before this one: id -> name (for carry-over)."""
    s = jira_sprints.c
    query = select(s.sprint_id, s.name).where(
        s.source_id == sprint["source_id"],
        s.board_id == sprint["board_id"],
        s.state == "closed",
        s.sprint_id != sprint["sprint_id"],
    )
    if sprint["start_at"] is not None:
        query = query.where(or_(s.start_at.is_(None), s.start_at < sprint["start_at"]))
    return {r.sprint_id: r.name for r in conn.execute(query)}


def _in_sprint(sprint: dict[str, Any]):
    f = jira_issue_facts.c
    return and_(f.source_id == sprint["source_id"], f.sprint_ids.contains([sprint["sprint_id"]]))


def _team_mapped(conn: Connection, source_id: uuid.UUID) -> bool:
    mapping = conn.execute(
        select(project_jira_sources.c.mapping).where(project_jira_sources.c.id == source_id)
    ).scalar()
    return bool(((mapping or {}).get("fields") or {}).get("team"))


def _add(load: dict[str, Any], category: str, points: float | None) -> None:
    for tally in (load["total"], load["by_category"][category]):
        tally["issues"] += 1
        if points is None:
            tally["unestimated"] += 1
        else:
            tally["points"] += points


def _blank() -> dict[str, Any]:
    zero = {"issues": 0, "points": 0.0, "unestimated": 0}
    return {"total": dict(zero), "by_category": {c: dict(zero) for c in CATEGORIES}}


# ---------------------------------------------------------------- routes


@router.get(
    BASE,
    response_model=SprintList,
    summary="The project's Jira boards and sprints, each board's default sprint, and how fresh the data is",
    responses={403: PROBLEM, 404: PROBLEM},
)
def list_sprints(request: Request, principal: CurrentPrincipal, project_id: uuid.UUID) -> SprintList:
    with tenant_session(principal.tenant_id, consistent=True) as conn:
        authorize(conn, principal, request, "project.read", project_id)
        sources = _freshness(conn, principal.tenant_id, project_id)
        reads = {
            r.source_id: r.boards
            for r in conn.execute(
                select(jira_sprint_reads.c.source_id, jira_sprint_reads.c.boards).where(
                    jira_sprint_reads.c.source_id.in_(list(sources))
                )
            )
        }
        rows = [
            dict(r)
            for r in conn.execute(
                select(jira_sprints).where(
                    jira_sprints.c.project_id == project_id,
                    jira_sprints.c.source_id.in_(list(sources)),
                    jira_sprints.c.deleted_at.is_(None),
                )
            ).mappings()
        ]
    boards = []
    for source_id, source in sources.items():
        known = {str(b["id"]): b["name"] for b in reads.get(source_id) or [] if b.get("type") == "scrum"}
        for r in rows:  # a board the last read did not list still shows its kept sprints
            if r["source_id"] == source_id:
                known.setdefault(r["board_id"], r["board_name"])
        for board_id, name in sorted(known.items(), key=lambda b: (b[1].casefold(), b[0])):
            ordered = _ordered([r for r in rows if r["source_id"] == source_id and r["board_id"] == board_id])
            boards.append(
                Board(
                    source_id=source_id,
                    jira_key=source.jira_key,
                    id=board_id,
                    name=name,
                    sprints=[_sprint(r) for r in ordered],
                    default_sprint_id=ordered[0]["id"] if ordered else None,
                )
            )
    return SprintList(sources=list(sources.values()), boards=boards)


@router.get(
    BASE + "/{sprint_id}",
    response_model=SprintBoard,
    summary="One sprint: freshness, statuses, allocation per assignee and team, carry-over and hidden counts",
    responses={403: PROBLEM, 404: PROBLEM},
)
def sprint_board(
    request: Request, principal: CurrentPrincipal, project_id: uuid.UUID, sprint_id: uuid.UUID
) -> SprintBoard:
    f = jira_issue_facts.c
    with tenant_session(principal.tenant_id, consistent=True) as conn:
        authorize(conn, principal, request, "project.read", project_id)
        sources = _freshness(conn, principal.tenant_id, project_id)
        sprint = _load_sprint(conn, project_id, sprint_id, sources)
        earlier = _earlier(conn, sprint)
        teams_on = _team_mapped(conn, sprint["source_id"])
        facts = [
            dict(r)
            for r in conn.execute(
                select(
                    f.issue_id,
                    f.status,
                    f.category,
                    f.assignee_id,
                    f.assignee_name,
                    f.points,
                    f.team,
                    f.sprint_ids,
                    f.withheld,
                ).where(_in_sprint(sprint))
            ).mappings()
        ]
    shown = [x for x in facts if not x["withheld"]]
    totals, statuses = _blank(), {}
    people: dict[str | None, dict[str, Any]] = {}
    teams: dict[str | None, dict[str, Any]] = {}
    carried = 0
    for x in shown:
        category = x["category"] or "in_progress"
        _add(totals, category, x["points"])
        key = (category, x["status"] or "")
        statuses[key] = statuses.get(key, 0) + 1
        person = people.setdefault(x["assignee_id"], _blank() | {"name": x["assignee_name"] or "Unassigned"})
        _add(person, category, x["points"])
        if teams_on:
            team = teams.setdefault(x["team"], _blank() | {"name": x["team"] or "No team"})
            _add(team, category, x["points"])
        carried += any(s in earlier for s in x["sprint_ids"])
    synced = {x["issue_id"] for x in facts}
    read = sprint["issues_read_at"] is not None
    return SprintBoard(
        sprint=_sprint(sprint),
        board_id=sprint["board_id"],
        board_name=sprint["board_name"],
        source=sources[sprint["source_id"]],
        issues_read_at=sprint["issues_read_at"],
        totals=Load(**totals),
        statuses=[
            Status(category=c, name=n, issues=k)
            for (c, n), k in sorted(statuses.items(), key=lambda i: (CATEGORIES.index(i[0][0]), i[0][1]))
        ],
        assignees=[
            Person(assignee_id=a, **p)
            for a, p in sorted(people.items(), key=lambda i: (i[0] is None, i[1]["name"].casefold()))
        ],
        teams=[
            Team(team=t, **v)
            for t, v in sorted(teams.items(), key=lambda i: (i[0] is None, i[1]["name"].casefold()))
        ]
        if teams_on
        else None,
        carried_over=carried,
        hidden=Hidden(
            withheld=len(facts) - len(shown),
            outside_source=sprint["outside_count"] if read else None,
            not_synced=len(set(sprint["issue_ids"] or []) - synced) if read else None,
        ),
    )


def _encode(rank: int, issue: int) -> str:
    return base64.urlsafe_b64encode(json.dumps([rank, issue]).encode()).decode().rstrip("=")


def _decode(cursor: str) -> tuple[int, int]:
    try:
        rank, issue = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        return int(rank), int(issue)
    except (ValueError, TypeError) as exc:
        raise ApiError(400, "INVALID_CURSOR", "Bad request", "That cursor is not from this list") from exc


@router.get(
    BASE + "/{sprint_id}/issues",
    response_model=IssuePage,
    summary="The sprint's issues, by status category then creation, filtered and paged",
    responses={400: PROBLEM, 403: PROBLEM, 404: PROBLEM, 422: PROBLEM},
)
def sprint_issues(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    sprint_id: uuid.UUID,
    category: Category | None = None,
    assignee: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
    unassigned: bool = False,
    team: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> IssuePage:
    if assignee and unassigned:
        raise ApiError(422, "INVALID_QUERY", "Unprocessable", "Choose an assignee or Unassigned, not both")
    f = jira_issue_facts.c
    rank = case({c: i for i, c in enumerate(CATEGORIES)}, value=f.category, else_=1)
    number = cast(f.issue_id, BigInteger)  # Jira issue ids are numbers: creation order
    with tenant_session(principal.tenant_id, consistent=True) as conn:
        authorize(conn, principal, request, "project.read", project_id)
        sources = _freshness(conn, principal.tenant_id, project_id)
        sprint = _load_sprint(conn, project_id, sprint_id, sources)
        earlier = _earlier(conn, sprint)
        query = select(jira_issue_facts, rank.label("rank"), number.label("n")).where(
            _in_sprint(sprint), f.withheld.is_(False)
        )
        if category:
            query = query.where(f.category == category)
        if assignee:
            query = query.where(f.assignee_id == assignee)
        if unassigned:
            query = query.where(f.assignee_id.is_(None))
        if team:
            query = query.where(f.team == team)
        if cursor:
            r, n = _decode(cursor)
            query = query.where(or_(rank > r, and_(rank == r, number > n)))
        rows = [dict(x) for x in conn.execute(query.order_by(rank, number).limit(limit + 1)).mappings()]
    more = len(rows) > limit
    rows = rows[:limit]
    items = [
        Issue(
            issue_id=r["issue_id"],
            key=r["key"],
            issue_type=r["issue_type"],
            parent_key=r["parent_key"],
            status=r["status"],
            category=r["category"] or "in_progress",
            assignee_id=r["assignee_id"],
            assignee_name=r["assignee_name"],
            points=r["points"],
            team=r["team"],
            carried_over_from=[earlier[s] for s in r["sprint_ids"] if s in earlier],
        )
        for r in rows
    ]
    return IssuePage(items=items, next_cursor=_encode(rows[-1]["rank"], rows[-1]["n"]) if more else None)
