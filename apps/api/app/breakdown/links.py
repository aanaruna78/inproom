"""Published nodes and their Jira issues: what a person changed there (INPROOM-339 / story INPROOM-50).

A link says how a node's issue compares with what INPROOM last published:
- `in_sync`: every tracked field is as published. `changed`: some differ, named in `differences`;
- `missing`: Jira has no such issue (deleted, or not visible to the connection's account);
- `moved`: Jira answers under another key or project. The new key is shown, never followed;
- `withheld`: the issue is under a Jira security level the source does not serve: no value is kept;
- `unchecked`: not read yet. `unlinked`: a person dropped the link (INPROOM-340).

Tracked: the fields INPROOM wrote, the parent and the issue type. Where INPROOM did not write the parent or
the type (a reused or updated existing issue), the first check is the baseline. The status is kept for
information and is never a difference.

The `breakdown_links` job reads the issues live, because the synced copy does not hold every field. It runs
after a Jira sync that touched a linked issue, and when a publish run ends. It ONLY READS Jira and never
changes a node, so INPROOM's own publish coming back as a webhook reads as equal and ends there. A failed
read keeps the last known state and its time. Each issue is recorded as soon as it is read, so a rate limit
resumes where it stopped: a hint holds when the check was asked for, and an issue read since then is done.
"""

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Connection, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.breakdown import published
from app.connectors.base import NotFoundOrNoAccess
from app.content.ingest import security_allows
from app.db import tenant_session
from app.db_schema import breakdown_links, breakdown_nodes, breakdown_publish_runs, breakdown_trees
from app.sync import queue
from app.sync.worker import JobContext, SkipJob, handler
from app.tools.jira_write import is_empty, text_of

log = logging.getLogger("inproom.breakdown")
KIND = "breakdown_links"
ALWAYS = ("summary", "project", "parent", "issuetype", "status", "security", "updated")


# ---------------------------------------------------------------- the difference rules (pure)


def same(published_value: Any, live: Any) -> bool:
    """Whether Jira still holds what was published, as a person reads it. A node's Jira fields are text, so
    text also matches an option by its id, key, value or name, and a number by its amount."""
    if is_empty(published_value) and is_empty(live):
        return True
    if isinstance(published_value, str) and isinstance(live, dict) and live.get("type") != "doc":
        return published_value.strip() in {str(live[k]) for k in ("id", "key", "value", "name") if k in live}
    if isinstance(published_value, str) and isinstance(live, int | float) and not isinstance(live, bool):
        try:
            return float(published_value) == float(live)
        except ValueError:
            return False
    return bool(text_of(published_value) == text_of(live))


def tracked(fields: dict[str, Any], content: dict[str, Any]) -> dict[str, Any]:
    """The live values worth keeping: what INPROOM wrote, the parent's key and the issue type."""
    parent, itype = fields.get("parent") or {}, fields.get("issuetype") or {}
    return {k: fields.get(k) for k in sorted(content)} | {
        "parent": parent.get("key"),
        "issuetype": {"id": str(itype.get("id")), "name": itype.get("name")},
    }


def expected(known: dict[str, Any], baseline: dict[str, Any], live: dict[str, Any]) -> dict[str, Any]:
    """The parent and type to compare with: what INPROOM created the issue with, else the first check's."""
    out = {}
    for name, value in (("parent", live["parent"]), ("issuetype", live["issuetype"]["id"])):
        written = known.get("type" if name == "issuetype" else name, ...)
        out[name] = written if written is not ... else baseline.get(name, value)
    return out


def differences(content: dict[str, Any], place: dict[str, Any], live: dict[str, Any]) -> list[str]:
    out = [k for k in sorted(content) if not same(content[k], live.get(k))]
    if place["parent"] != live["parent"]:
        out.append("parent")
    if place["issuetype"] != live["issuetype"]["id"]:
        out.append("issuetype")
    return out


def judge(
    link: dict[str, Any], known: dict[str, Any], source: dict[str, Any], issue: dict[str, Any] | None
) -> dict[str, Any]:
    """The link's new values after reading its issue (None: Jira has none under that key)."""
    cleared = {"live": None, "differences": [], "live_updated": None, "live_status": None, "moved_to": None}
    if issue is None:
        reason = "Jira has no such issue: deleted, or no longer visible to the connection's account"
        return cleared | {"state": "missing", "reason": reason}
    fields = issue.get("fields") or {}
    seen = {"issue_id": str(issue["id"])}
    level = (fields.get("security") or {}).get("name")
    if not security_allows(source.get("security"), level):
        reason = "under a Jira security level this source does not serve"
        return cleared | seen | {"state": "withheld", "reason": reason}
    project = (fields.get("project") or {}).get("key")
    if issue.get("key") != link["jira_key"] or (project and project != source["jira_key"]):
        reason = f"moved to {issue.get('key')} (project {project})"
        return cleared | seen | {"state": "moved", "moved_to": issue.get("key"), "reason": reason}
    live = tracked(fields, known["content"])
    place = expected(known, link["baseline"] or {}, live)
    changed = differences(known["content"], place, live)
    return seen | {
        "state": "changed" if changed else "in_sync",
        "baseline": place,
        "live": live,
        "differences": changed,
        "live_updated": fields.get("updated"),
        "live_status": (fields.get("status") or {}).get("name"),
        "moved_to": None,
        "reason": None,
    }


# ---------------------------------------------------------------- triggers


def _enqueue(conn: Connection, tenant_id: Any, project_id: Any, hints: list[str]) -> bool:
    tree_id = conn.execute(
        select(breakdown_trees.c.id).where(breakdown_trees.c.project_id == project_id)
    ).scalar_one_or_none()
    if tree_id is None:
        return False
    asked = datetime.now(UTC).isoformat()
    # one key per hint: joining a queued job merges the keys, so no issue is forgotten
    queue.enqueue(conn, tenant_id, project_id, KIND, tree_id, "manual", hints=dict.fromkeys(hints, asked))
    return True


def enqueue_all(conn: Connection, tenant_id: Any, project_id: Any) -> bool:
    """Check every linked issue of the project's breakdown, if it has one."""
    return _enqueue(conn, tenant_id, project_id, ["all"])


def after_sync(
    conn: Connection, source: dict[str, Any], changed: list[str], deleted: list[str], full: bool
) -> None:
    """A Jira sync of this source found these issue ids changed or gone: check the linked ones among them.
    A full sync (daily) checks every link of the source, which also repairs a check that was lost."""
    li = breakdown_links.c
    stmt = select(li.issue_id).where(
        li.project_id == source["project_id"], li.source_id == source["id"], li.state != "unlinked"
    )
    ids = [*changed, *deleted]
    if not full:
        if not ids:
            return
        stmt = stmt.where(or_(li.issue_id.in_(ids), li.issue_id.is_(None)))
    found = [x.issue_id for x in conn.execute(stmt)]
    if found:
        hints = ["all"] if full or None in found else [f"i:{x}" for x in found]
        _enqueue(conn, source["tenant_id"], source["project_id"], hints)


# ---------------------------------------------------------------- the job


def _refresh(conn: Connection, job: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[Any, dict[str, Any]]]:
    """Make the links follow what is published, and return (links, what was published by node)."""
    n = breakdown_nodes.c
    nodes = [
        dict(r)
        for r in conn.execute(
            select(n.id, n.published_key).where(
                n.tree_id == job["source_id"], n.published_key.is_not(None), n.removed_at.is_(None)
            )
        ).mappings()
    ]
    known = {k: v for k, v in published.issued(conn, nodes).items() if v["source_id"]}
    for node_id, k in known.items():
        values = {"source_id": uuid.UUID(k["source_id"]), "jira_key": k["key"]}
        fresh = {"state": "unchecked", "issue_id": None, "baseline": {}, "live": None, "differences": []}
        stmt = pg_insert(breakdown_links).values(
            tenant_id=job["tenant_id"], project_id=job["project_id"], node_id=node_id, **values
        )
        conn.execute(  # published as another issue since (unlinked, then created again): start afresh
            stmt.on_conflict_do_update(
                index_elements=[breakdown_links.c.node_id],
                set_=values
                | fresh
                | {
                    "checked_at": None,
                    "moved_to": None,
                    "reason": None,
                    "updated_at": func.clock_timestamp(),
                },
                where=breakdown_links.c.jira_key != stmt.excluded.jira_key,
            )
        )
    li = breakdown_links.c
    rows = conn.execute(
        select(breakdown_links)
        .where(li.node_id.in_(list(known)), li.state != "unlinked")
        .order_by(li.source_id, li.jira_key)
    ).mappings()
    return [dict(r) for r in rows], known


def _due(link: dict[str, Any], hints: dict[str, Any]) -> bool:
    asked = [hints[k] for k in ("all", f"i:{link['issue_id']}") if hints.get(k)]
    if link["checked_at"] is None:
        return True
    return any(datetime.fromisoformat(a) > link["checked_at"] for a in asked)


def _record(ctx: JobContext, link: dict[str, Any], values: dict[str, Any], at: datetime) -> None:
    from app import audit

    li = breakdown_links.c
    with tenant_session(ctx.tenant) as conn:
        queue.still_ours(conn, ctx.job)
        recorded = conn.execute(
            update(breakdown_links)
            # published again, unlinked or decided on while Jira was read: that check is out of date
            .where(
                li.id == link["id"],
                li.jira_key == link["jira_key"],
                li.updated_at == link["updated_at"],
            )
            .values(**values, checked_at=at, updated_at=func.clock_timestamp())
        ).rowcount
        if recorded and (values["state"], values["differences"]) != (link["state"], link["differences"]):
            audit.record(
                conn,
                ctx.principal,
                "breakdown.link.checked",
                "breakdown_node",
                str(link["node_id"]),
                trace_id=ctx.trace_id,
                payload={
                    "jira_key": link["jira_key"],
                    "state": values["state"],
                    "was": link["state"],
                    "differences": values["differences"],  # field names, never their values
                },
                project_id=link["project_id"],
            )


@handler(KIND)
def check_links(ctx: JobContext) -> dict[str, Any]:
    from app.connectors.registry import jira_for
    from app.modules.jira_sources import _sources
    from app.sync.handlers import load_connection_and_token

    job = ctx.job
    with tenant_session(ctx.tenant) as conn:
        pr = breakdown_publish_runs.c
        if conn.execute(
            select(pr.id).where(pr.project_id == job["project_id"], pr.status == "running")
        ).first():
            raise SkipJob("publishing is running: its end checks the links")
        links, known = _refresh(conn, job)
        due = [x for x in links if _due(x, job["hints"] or {})]
    counts: dict[str, int] = {}
    skipped: dict[str, str] = {}
    for source_id in sorted({x["source_id"] for x in due}, key=str):
        with tenant_session(ctx.tenant) as conn:
            found = _sources(conn, ctx.tenant, id=source_id)
            if not found or found[0]["status"] != "ACTIVE":
                skipped[str(source_id)] = "the Jira project is paused or no longer selected"
                continue
            source = found[0]
            try:
                row, token = load_connection_and_token(conn, ctx.tenant, source["connection_id"])
            except SkipJob as exc:
                skipped[str(source_id)] = str(exc)
                continue
        provider = jira_for(row, token, ctx.transports)
        try:
            project_seen = False
            for link in (x for x in due if x["source_id"] == source_id):
                content = known[link["node_id"]]["content"]
                at = datetime.now(UTC)  # before the read: a change after it is asked for again
                issue = provider.get_issue(link["jira_key"], sorted({*ALWAYS, *content}))
                if issue is None and not project_seen:
                    # Jira answers "no such issue" for a project the account lost too: that is not a deletion
                    try:
                        provider.get_project(source["jira_key"])
                    except NotFoundOrNoAccess:
                        skipped[str(source_id)] = "the Jira project is not readable"
                        break
                    project_seen = True
                values = judge(link, known[link["node_id"]], source, issue)
                _record(ctx, link, values, at)
                counts[values["state"]] = counts.get(values["state"], 0) + 1
        finally:
            provider.close()
    log.info(
        "breakdown.links.checked",
        extra={"tree": str(job["source_id"]), "n_skipped_sources": len(skipped)}
        | {f"n_{k}": v for k, v in counts.items()},
    )
    result = {"checked": counts, "skipped": skipped}
    with tenant_session(ctx.tenant) as conn:
        queue.finish(conn, job, result)
    return result
