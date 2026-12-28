"""Keeping a Jira source's sprints and issue facts current (INPROOM-351 / story INPROOM-51, agreed
2026-12-21).

Every Jira sync run, in two steps:
- `read`, before the run's transaction (as the issue fetch is): the project's boards, each scrum board's
  sprints, and for active and future sprints the ids of the issues in them. Jira refusing or failing this
  read never fails the sync: the reason is kept and shown on the sprint board.
- `store`, in the run's transaction (with the issue records): sprints upserted and those gone from Jira marked
  deleted; one fact row per fetched issue, deleted issues' rows removed. Every write is keyed by (source, Jira
  id), so a retried or repeated run never duplicates anything.

A withheld issue (its security level is not allowed, INPROOM-188) keeps only its id and sprints: the board
counts it and never shows it. Nothing here writes to Jira.
"""

import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Connection, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.connectors.base import ProviderError
from app.connectors.jira import Board, JiraProvider, Sprint
from app.db_schema import (
    jira_issue_facts,
    jira_sprint_reads,
    jira_sprints,
    readiness_findings,
    readiness_overrides,
    readiness_results,
    readiness_runs,
)
from app.modules.jira_issues import _field_id, _sprint_ids
from app.modules.jira_schema import CATEGORY

log = logging.getLogger(__name__)
READ_STATES = ("active", "future")  # sprints whose issue ids are read on every run


@dataclass
class SprintRead:
    boards: list[Board] = field(default_factory=list)
    sprints: list[Sprint] = field(default_factory=list)
    members: dict[str, list[tuple[str, str | None]]] = field(default_factory=dict)  # sprint id -> issues
    error_code: str | None = None
    error_message: str | None = None
    seconds: float = 0.0
    # INPROOM-354: every sprint each board listed (before keeping one per sprint), for schema discovery, and
    # whether the boards and their sprints were all listed (a later member read may still fail)
    listed: list[Sprint] = field(default_factory=list)
    listed_ok: bool = False


def read(provider: JiraProvider, source: dict[str, Any]) -> SprintRead:
    """Boards, sprints and the issues of active and future sprints. Never raises a provider error."""
    out = SprintRead()
    started = time.monotonic()
    try:
        out.boards = provider.boards(source["jira_key"])
        seen: set[str] = set()
        for board in out.boards:
            for sprint in provider.sprints(board):
                out.listed.append(sprint)
                if sprint.id in seen:  # a board may show another board's sprint: its own board keeps it
                    continue
                if sprint.origin_board_id and sprint.origin_board_id != board.id:
                    if any(b.id == sprint.origin_board_id for b in out.boards):
                        continue
                seen.add(sprint.id)
                out.sprints.append(sprint)
        out.listed_ok = True
        for sprint in out.sprints:
            if sprint.state in READ_STATES:
                out.members[sprint.id] = provider.sprint_issues(sprint.id)
    except ProviderError as exc:
        out.error_code, out.error_message = exc.code, str(exc)[:500]
        log.warning("sprint read refused for source %s: %s", source["id"], exc.code)
    out.seconds = round(time.monotonic() - started, 3)
    return out


def _when(value: str | None) -> datetime | None:
    """Jira dates: ISO with an offset (Cloud), with milliseconds, or a plain date."""
    if not value:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(value.replace("Z", "+0000"), fmt)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except ValueError:
        return None


def _team(value: Any) -> str | None:
    """An Atlassian team ({id, name} or {title}), a select option ({value}), or plain text."""
    if isinstance(value, dict):
        for k in ("name", "title", "value"):
            if isinstance(value.get(k), str) and value[k].strip():
                return value[k].strip()[:200]
        return None
    if isinstance(value, list):  # a multi-select: the first option
        return next((t for t in (_team(v) for v in value) if t), None)
    if isinstance(value, str) and value.strip():
        return value.strip()[:200]
    return None


BLANK = (  # what a withheld issue's fact row never holds
    "key",
    "issue_type",
    "parent_key",
    "status",
    "category",
    "assignee_id",
    "assignee_name",
    "points",
    "team",
    "kind",
)


def facts(issue: dict[str, Any], mapping: dict[str, Any] | None, withheld: bool) -> dict[str, Any]:
    """The board's view of one issue. Pure: unit-tested. A withheld issue keeps only its sprints."""
    mapping = mapping or {}
    raw = issue.get("fields") or {}
    sprint_field = _field_id(mapping, "sprint")
    row: dict[str, Any] = {
        "issue_id": str(issue["id"]),
        "sprint_ids": _sprint_ids(raw.get(sprint_field)) if sprint_field else [],
        "withheld": withheld,
        "updated": raw.get("updated"),
    }
    if withheld:
        return row | dict.fromkeys(BLANK) | {"links": []}
    status = raw.get("status") or {}
    category_key = (status.get("statusCategory") or {}).get("key", "indeterminate")
    assignee = raw.get("assignee") or {}
    points_field = _field_id(mapping, "story_points")
    points = raw.get(points_field) if points_field else None
    team_field = _field_id(mapping, "team")
    return row | {
        "key": issue.get("key"),
        "issue_type": (raw.get("issuetype") or {}).get("name"),
        "parent_key": (raw.get("parent") or {}).get("key"),
        "status": status.get("name"),
        "category": (mapping.get("statuses") or {}).get(
            str(status.get("id")), CATEGORY.get(category_key, "in_progress")
        ),
        "assignee_id": assignee.get("accountId") or assignee.get("name") or assignee.get("key"),
        "assignee_name": assignee.get("displayName"),
        "points": float(points) if isinstance(points, int | float) and not isinstance(points, bool) else None,
        "team": _team(raw.get(team_field)) if team_field else None,
        "kind": (mapping.get("issue_types") or {}).get(str((raw.get("issuetype") or {}).get("id")), "other"),
        "links": links(raw.get("issuelinks")),
    }


def links(value: Any) -> list[dict[str, Any]]:
    """INPROOM-355: an issue's Jira links, each from this issue's side: the link type's name, the direction
    ("outward": this issue `blocks` the target; "inward": the target blocks this one) and the target."""
    out = []
    for link in value or []:
        if not isinstance(link, dict):
            continue
        name = str((link.get("type") or {}).get("name") or "")[:100]
        for side, direction in (("outwardIssue", "outward"), ("inwardIssue", "inward")):
            target = link.get(side)
            if isinstance(target, dict) and target.get("id") is not None:
                out.append(
                    {
                        "type": name,
                        "direction": direction,
                        "target_id": str(target["id"]),
                        "target_key": target.get("key"),
                    }
                )
    return out


def store(
    conn: Connection,
    tenant: uuid.UUID,
    source: dict[str, Any],
    got: SprintRead,
    issue_facts: list[dict[str, Any]],
    deleted: list[str],
    full: bool,
) -> dict[str, Any]:
    """Write what one sync run read, in its transaction. Returns counts for the job result."""
    scope = {"tenant_id": tenant, "project_id": source["project_id"], "source_id": source["id"]}
    now = datetime.now(UTC)
    f = jira_issue_facts
    for row in issue_facts:
        stmt = pg_insert(f).values(**scope, **row)
        conn.execute(
            stmt.on_conflict_do_update(
                constraint="uq_jira_issue_facts_source_issue",
                set_={k: stmt.excluded[k] for k in row if k != "issue_id"} | {"updated_at": func.now()},
            )
        )
    if deleted:
        conn.execute(delete(f).where(f.c.source_id == source["id"], f.c.issue_id.in_(deleted)))
    counts: dict[str, Any] = {"facts": len(issue_facts), "facts_deleted": len(deleted)}
    read_row: dict[str, Any] = {
        "read_at": now,
        "error_code": got.error_code,
        "error_message": got.error_message,
    }
    if full:
        read_row["facts_full_at"] = read_row["links_full_at"] = now
    if got.error_code is None:
        read_row["boards"] = [{"id": b.id, "name": b.name, "type": b.type} for b in got.boards]
        counts |= _store_sprints(conn, scope, source, got, now)
    counts |= {"sprint_read": got.error_code or "ok", "sprint_read_seconds": got.seconds}
    stmt = pg_insert(jira_sprint_reads).values(**scope, **read_row)
    conn.execute(
        stmt.on_conflict_do_update(
            constraint="uq_jira_sprint_reads_source",
            set_={k: stmt.excluded[k] for k in read_row} | {"updated_at": func.now()},
        )
    )
    return counts


def _store_sprints(
    conn: Connection, scope: dict[str, Any], source: dict[str, Any], got: SprintRead, now: datetime
) -> dict[str, int]:
    s = jira_sprints
    boards = {b.id: b for b in got.boards}
    project = str(source["jira_project_id"])
    for sprint in got.sprints:
        board = boards.get(sprint.origin_board_id or "") or boards[sprint.board_id]
        row: dict[str, Any] = {
            "sprint_id": sprint.id,
            "board_id": board.id,
            "board_name": board.name,
            "name": sprint.name,
            "state": sprint.state if sprint.state in ("future", "active", "closed") else "future",
            "goal": sprint.goal,
            "start_at": _when(sprint.start),
            "end_at": _when(sprint.end),
            "complete_at": _when(sprint.complete),
            "deleted_at": None,
        }
        if sprint.id in got.members:
            members = got.members[sprint.id]
            row |= {
                "issue_ids": sorted({i for i, p in members if p == project}),
                "outside_count": len({i for i, p in members if p != project}),
                "issues_read_at": now,
            }
        stmt = pg_insert(s).values(**scope, **row)
        conn.execute(
            stmt.on_conflict_do_update(
                constraint="uq_jira_sprints_source_sprint",
                set_={k: stmt.excluded[k] for k in row if k != "sprint_id"} | {"updated_at": func.now()},
            )
        )
    gone = conn.execute(
        update(s)
        .where(
            s.c.source_id == source["id"],
            s.c.deleted_at.is_(None),
            s.c.sprint_id.not_in([x.id for x in got.sprints] or [""]),
        )
        .values(deleted_at=now, updated_at=func.now())
    ).rowcount
    return {"sprints": len(got.sprints), "sprints_deleted": gone}


def withhold(conn: Connection, source_id: uuid.UUID, issue_ids: list[str]) -> int:
    """A changed security policy withholds stored issues at once: their facts keep only id and sprints."""
    if not issue_ids:
        return 0
    f = jira_issue_facts
    return conn.execute(
        update(f)
        .where(f.c.source_id == source_id, f.c.issue_id.in_(issue_ids))
        .values(**dict.fromkeys(BLANK), links=[], withheld=True, updated_at=func.now())
    ).rowcount


def forget(conn: Connection, project_id: uuid.UUID, live_sources: Any) -> int:
    """Sprint data of sources no longer in the project (the purge job)."""
    removed = 0
    for table in (jira_issue_facts, jira_sprints, jira_sprint_reads):
        removed += conn.execute(
            delete(table).where(table.c.project_id == project_id, table.c.source_id.not_in(live_sources))
        ).rowcount
    # INPROOM-355: the source's readiness runs, results, findings and overrides go with it
    gone_results = select(readiness_results.c.id).where(
        readiness_results.c.project_id == project_id, readiness_results.c.source_id.not_in(live_sources)
    )
    removed += conn.execute(
        delete(readiness_findings).where(readiness_findings.c.result_id.in_(gone_results))
    ).rowcount
    for table in (readiness_results, readiness_overrides, readiness_runs):
        removed += conn.execute(
            delete(table).where(table.c.project_id == project_id, table.c.source_id.not_in(live_sources))
        ).rowcount
    return removed
