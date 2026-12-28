"""Readiness runs (INPROOM-355 / story INPROOM-52, agreed 2026-12-28).

A run analyses the stories of one sprint, or of the backlog, of one Jira source, from what the Jira sync
stored (never Jira itself):
- **scope:** the issues mapped as Story in the sprint (as the sprint board counts them), or for the backlog
  the source's not-done stories in no active or future sprint. Other types are counted as not analysed, and
  withheld issues as hidden. At most `MAX_STORIES`, most recently updated first; the rest are left out;
- **pinning:** when the run starts, each story's current record revision (id and sha256) is fixed in the run,
  so a story changed later shows the result as stale;
- **analysis**, in chunks of `CHUNK` stories, each chunk in its own transaction: the rules (`rules.py`) and
  the dependency graph (`graph.py`), then one result row and its findings per story, keyed by (run, issue). A
  retried or resumed job skips the stories it already stored, so nothing is ever duplicated.
Nothing here writes to Jira.
"""

import hashlib
import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Connection, and_, func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app import audit
from app.auth import Principal
from app.authz import policy
from app.authz.guard import member_roles
from app.content import store as blobs
from app.content.revisions import revision_bytes
from app.db import tenant_session
from app.db_schema import (
    jira_issue_facts,
    jira_sprints,
    project_jira_sources,
    projects,
    readiness_findings,
    readiness_results,
    readiness_runs,
    source_objects,
    source_revisions,
)
from app.readiness import context as rc
from app.readiness import graph as dep
from app.readiness import model as rm
from app.readiness import rules
from app.sync import queue
from app.sync.worker import JobContext, handler

log = logging.getLogger("inproom.readiness")
RUN = "project.requirements.edit"
MAX_STORIES = 200
CHUNK = 25
ACTIVE = ("queued", "running")
CONTEXT_NOT_RUN = "The check against project documents did not run"
MODEL_RETRIES = 3  # job retries on a retryable model error before the rest of the run goes without it
RULES_ONLY_REASON = {
    "MODEL_NOT_CONFIGURED": "No model is configured for this check",
    "MODEL_POLICY_DENIED": "The project's model policy does not allow a model for this check",
    "MODEL_KEY_UNAVAILABLE": "The project's model key is missing or revoked",
    "MODEL_UNSUPPORTED_CAPABILITY": "The configured model cannot give typed output",
    "MODEL_CREDENTIAL_INVALID": "The model provider refused the deployment's credential",
    "SECRET_INTEGRITY": "The model key could not be read",
}


# ---------------------------------------------------------------- scope and pinning


def _states(conn: Connection, source_id: uuid.UUID) -> dict[str, str]:
    s = jira_sprints.c
    return {
        r.sprint_id: r.state
        for r in conn.execute(
            select(s.sprint_id, s.state).where(s.source_id == source_id, s.deleted_at.is_(None))
        )
    }


def scope_rows(
    conn: Connection, source_id: uuid.UUID, sprint: dict[str, Any] | None
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """The stories in scope (capped, most recently updated first) and what else the scope holds, as counts."""
    f = jira_issue_facts.c
    where = [f.source_id == source_id]
    if sprint is not None:
        where.append(f.sprint_ids.contains([sprint["sprint_id"]]))
    else:
        planned = [k for k, state in _states(conn, source_id).items() if state in ("active", "future")]
        where.append(or_(f.category.is_(None), f.category != "done"))
        if planned:
            where.append(~f.sprint_ids.has_any(array(planned)))
    rows = [dict(r) for r in conn.execute(select(jira_issue_facts).where(and_(*where))).mappings()]
    hidden = sum(1 for r in rows if r["withheld"])
    stories = [r for r in rows if not r["withheld"] and r["kind"] == "story"]
    other = len(rows) - hidden - len(stories)
    stories.sort(key=lambda r: r["key"] or "")
    stories.sort(key=lambda r: r["updated"] or "", reverse=True)  # stable: newest first, then by key
    kept = stories[:MAX_STORIES]
    return kept, {
        "in_scope": len(stories),
        "left_out": len(stories) - len(kept),
        "not_analysed": other,
        "hidden": hidden,
    }


def pin(
    conn: Connection, project_id: uuid.UUID, source_id: uuid.UUID, stories: list[dict[str, Any]]
) -> list[dict]:
    """Each story's current record revision: {issue_id, key, revision_id, sha256} (None when not stored)."""
    o, r = source_objects.c, source_revisions.c
    ids = [s["issue_id"] for s in stories]
    current = {
        row.external_id: row
        for row in conn.execute(
            select(o.external_id, r.id, r.content_sha256, r.purged_at)
            .select_from(source_objects.join(source_revisions, r.id == o.current_revision_id))
            .where(
                o.project_id == project_id,
                o.source_kind == "jira",
                o.source_id == source_id,
                o.status == "CURRENT",
                o.external_id.in_(ids),
            )
        )
    }
    out = []
    for s in stories:
        row = current.get(s["issue_id"])
        stored = row is not None and row.purged_at is None
        out.append(
            {
                "issue_id": s["issue_id"],
                "key": s["key"],
                "revision_id": str(row.id) if stored else None,
                "sha256": row.content_sha256 if stored else None,
            }
        )
    return out


def fingerprint(pinned: list[dict[str, Any]]) -> str:
    pairs = sorted((p["issue_id"], p["sha256"] or "") for p in pinned)
    return hashlib.sha256(json.dumps(pairs, separators=(",", ":")).encode()).hexdigest()


def load_sprint(conn: Connection, sprint_id: uuid.UUID | None) -> dict[str, Any] | None:
    if sprint_id is None:
        return None
    row = conn.execute(select(jira_sprints).where(jira_sprints.c.id == sprint_id)).mappings().first()
    return dict(row) if row else None


# ---------------------------------------------------------------- one story


def _record(store: blobs.BlobStore, conn: Connection, pinned: dict[str, Any]) -> dict[str, Any] | None:
    if pinned["revision_id"] is None:
        return None
    rev = conn.execute(
        select(source_revisions).where(source_revisions.c.id == uuid.UUID(pinned["revision_id"]))
    )
    row = rev.mappings().first()
    if row is None:
        return None
    try:
        return json.loads(revision_bytes(store, dict(row)))
    except (blobs.BlobMissing, blobs.BlobCorrupt, ValueError):
        return None


def assess(
    record: dict[str, Any] | None,
    pinned: dict[str, Any],
    mapping: dict[str, Any] | None,
    graph: dep.Graph,
    scope_sprint: str | None,
    states: dict[str, str],
    context: "rules.Check | None" = None,
    context_findings: list[rules.Finding] | None = None,
) -> dict[str, Any]:
    """One story's result: status, checks, findings and dependencies. Pure. `context` is the context check's
    outcome (INPROOM-356): not checked, with the given reason, when it did not run."""
    checks: list[rules.Check] = []
    findings: list[rules.Finding] = []
    summary = ""
    if record is None:
        reason = "The story's stored Jira record is not available (not synced yet, or purged)"
        checks += [rules.Check(c, "not_checked", reason) for c in ("criteria", "description", "estimate")]
        findings.append(
            rules.Finding(
                "criteria",
                "content_unavailable",
                "review",
                reason + ": a person checks the story in Jira, or syncs it and analyses again",
                [{"type": "story", "key": pinned["key"]}],
            )
        )
    else:
        story = rules.story(record, mapping)
        summary = story.summary
        own_checks, own = rules.check(story)
        checks += own_checks
        findings += own
    dep_check, dep_findings, deps = dep.check(graph, pinned["issue_id"], pinned["key"], scope_sprint, states)
    checks.append(dep_check)
    findings += dep_findings
    checks.append(context or rules.Check("context", "not_checked", CONTEXT_NOT_RUN))
    findings += context_findings or []
    return {
        "summary": summary,
        "status": rules.status(findings),
        "checks": [c.as_dict() for c in checks],
        "findings": findings,
        "dependencies": deps,
    }


def documents(conn: Connection, project_id: uuid.UUID, findings: list[rules.Finding]) -> None:
    """Each cited document gets the object and revision it was read from (INPROOM-357), so a later read can
    tell the document changed. A document no longer current gets neither and reads as changed."""
    cited = {
        (c["kind"], c["source_id"], c["external_id"])
        for f in findings
        for c in f.citations
        if c.get("type") == "document"
    }
    if not cited:
        return
    o = source_objects.c
    current = {
        (row.source_kind, str(row.source_id), row.external_id): (str(row.id), str(row.current_revision_id))
        for row in conn.execute(
            select(o.source_kind, o.source_id, o.external_id, o.id, o.current_revision_id).where(
                o.project_id == project_id,
                o.status == "CURRENT",
                tuple_(o.source_kind, o.source_id, o.external_id).in_(
                    [(k, uuid.UUID(s), e) for k, s, e in sorted(cited)]
                ),
            )
        )
    }
    for f in findings:
        for c in f.citations:
            if c.get("type") == "document":
                at = current.get((c["kind"], c["source_id"], c["external_id"]), (None, None))
                c["object_id"], c["revision_id"] = at


def store_result(
    conn: Connection, run: dict[str, Any], pinned: dict[str, Any], result: dict[str, Any]
) -> bool:
    """One story's result and findings, once: a second store for (run, issue) is a no-op. True if written."""
    row = conn.execute(
        pg_insert(readiness_results)
        .values(
            tenant_id=run["tenant_id"],
            project_id=run["project_id"],
            source_id=run["source_id"],
            run_id=run["id"],
            issue_id=pinned["issue_id"],
            key=pinned["key"],
            summary=result["summary"],
            revision_id=uuid.UUID(pinned["revision_id"]) if pinned["revision_id"] else None,
            revision_sha256=pinned["sha256"],
            status=result["status"],
            checks=result["checks"],
            dependencies=result["dependencies"],
        )
        .on_conflict_do_nothing(constraint="uq_readiness_results_run_issue")
        .returning(readiness_results.c.id)
    ).scalar()
    if row is None:
        return False
    documents(conn, run["project_id"], result["findings"])
    for n, f in enumerate(result["findings"], start=1):
        conn.execute(
            readiness_findings.insert().values(
                tenant_id=run["tenant_id"],
                result_id=row,
                n=n,
                check=f.check,
                kind=f.kind,
                leads_to=f.leads_to,
                detail=f.detail[:2000],
                citations=f.citations,
            )
        )
    return True


# ---------------------------------------------------------------- the job


def _lock(conn: Connection, run_id: uuid.UUID) -> dict[str, Any] | None:
    row = conn.execute(select(readiness_runs).where(readiness_runs.c.id == run_id).with_for_update())
    found = row.mappings().first()
    return dict(found) if found else None


def _set(conn: Connection, run: dict[str, Any], **values: Any) -> None:
    conn.execute(update(readiness_runs).where(readiness_runs.c.id == run["id"]).values(**values))


def _event(
    conn: Connection, run: dict[str, Any], action: str, trace: str, payload: dict, outcome: str = "SUCCESS"
):
    audit.record(
        conn,
        queue.system_principal(run["tenant_id"]),
        action,
        "readiness_run",
        str(run["id"]),
        trace_id=trace,
        outcome=outcome,
        payload={
            "source_id": str(run["source_id"]),
            "scope": run["scope"],
            "sprint_id": str(run["sprint_id"]) if run["sprint_id"] else None,
            "requested_by": run["requested_by"],
        }
        | payload,
        project_id=run["project_id"],
    )


def requester(conn: Connection, run: dict[str, Any]) -> Principal | None:
    principal = Principal(
        user_id=run["requested_by"], tenant_id=run["tenant_id"], roles=frozenset(run["requester_roles"])
    )
    mine = member_roles(conn, run["tenant_id"], run["project_id"], run["requested_by"])
    if (
        not policy.can_see_project(principal.roles, mine)
        or not policy.decide(principal.roles, mine, RUN).allowed
    ):
        return None
    return principal


def fail(conn: Connection, job: dict, run: dict, code: str, message: str, trace: str) -> dict[str, Any]:
    _set(
        conn,
        run,
        status="failed",
        error={"code": code, "message": message[:500]},
        finished_at=datetime.now(UTC),
    )
    _event(conn, run, "readiness.run.failed", trace, {"code": code}, outcome="FAILED")
    queue.finish(conn, job, {"failed": code})
    _log(run, "failed", run.get("counts") or {}, code=code)
    return {"failed": code}


def _log(run: dict[str, Any], status: str, counts: dict[str, Any], **extra: Any) -> None:
    """The telemetry line of a settled run (INPROOM-358): its outcome, stories by status, model calls,
    findings dropped, stories whose context was not checked, the model mode and how long it took. Never any
    story text."""
    model = run.get("model") or {}
    mode = "rules_only" if model.get("rules_only") else "degraded" if model.get("degraded") else "model"
    started = run.get("started_at")
    line = {
        "event": "readiness.run",
        "run_id": str(run["id"]),
        "tenant_id": str(run["tenant_id"]),
        "project_id": str(run["project_id"]),
        "scope": run["scope"],
        "status": status,
        "model_mode": mode,
        "model_code": (model.get("rules_only") or model.get("degraded") or {}).get("code"),
        "seconds": round((datetime.now(UTC) - started).total_seconds(), 3) if started else None,
    }
    log.info(json.dumps(line | {k: v for k, v in counts.items() if isinstance(v, int)} | extra))


def _source(conn: Connection, run: dict[str, Any]) -> dict[str, Any] | None:
    s = project_jira_sources.c
    row = (
        conn.execute(
            select(project_jira_sources).where(s.id == run["source_id"], s.project_id == run["project_id"])
        )
        .mappings()
        .first()
    )
    return dict(row) if row else None


def _start(conn: Connection, job: dict, run: dict, trace: str) -> dict[str, Any] | None:
    """Checks that still hold, then pins the stories (first start only). Returns the failure, if any."""
    if requester(conn, run) is None:
        return fail(conn, job, run, "ACCESS_REVOKED", "The requester may no longer analyse readiness", trace)
    project = conn.execute(select(projects.c.status).where(projects.c.id == run["project_id"])).scalar_one()
    if project == "ARCHIVED":
        return fail(conn, job, run, "PROJECT_ARCHIVED", "The project was archived", trace)
    if _source(conn, run) is None:
        return fail(conn, job, run, "SOURCE_NOT_FOUND", "The Jira source was removed from the project", trace)
    sprint = load_sprint(conn, run["sprint_id"])
    if run["scope"] == "sprint" and (sprint is None or sprint["deleted_at"] is not None):
        return fail(conn, job, run, "SPRINT_NOT_FOUND", "The sprint is gone from Jira", trace)
    if run["pinned"] is None:
        stories, counts = scope_rows(conn, run["source_id"], sprint)
        pinned = pin(conn, run["project_id"], run["source_id"], stories)
        _set(
            conn,
            run,
            status="running",
            started_at=datetime.now(UTC),
            pinned=pinned,
            fingerprint=fingerprint(pinned),
            counts=counts | {"model_calls": 0, "findings_dropped": 0, "context_not_checked": 0},
            model={"task": rm.STORIES_READINESS.name, "prompt_version": rm.STORIES_READINESS.prompt_version},
        )
        fresh = dict(
            conn.execute(select(readiness_runs).where(readiness_runs.c.id == run["id"])).mappings().one()
        )
        run.update(fresh)
    return None


def _done(conn: Connection, run_id: uuid.UUID) -> set[str]:
    r = readiness_results.c
    return set(conn.execute(select(r.issue_id).where(r.run_id == run_id)).scalars())


def _tally(conn: Connection, run_id: uuid.UUID) -> dict[str, int]:
    r = readiness_results.c
    rows = conn.execute(select(r.status, func.count()).where(r.run_id == run_id).group_by(r.status)).all()
    got = {status: n for status, n in rows}
    return {s: got.get(s, 0) for s in rules.STATUS_ORDER}


def _titles(conn: Connection, run: dict, graph: dep.Graph, deps: dict[str, dict]) -> dict[str, str]:
    """Issue id -> summary, for the visible issues linked to the chunk's stories (their stored titles)."""
    by_key = {str(r.get("key")): i for i, r in graph.known.items() if r.get("key") and not r.get("withheld")}
    ids: set[str] = set()
    for d in deps.values():
        ids |= {e["issue_id"] for e in (*d.get("blockers", []), *d.get("blocking", []))}
        ids |= {by_key[e["key"]] for e in d.get("related", []) if e["key"] in by_key}
        if d.get("parent_key") in by_key:
            ids.add(by_key[d["parent_key"]])
    if not ids:
        return {}
    o = source_objects.c
    rows = conn.execute(
        select(o.external_id, o.title).where(
            o.project_id == run["project_id"],
            o.source_kind == "jira",
            o.source_id == run["source_id"],
            o.status == "CURRENT",
            o.external_id.in_(sorted(ids)),
        )
    )
    return {r.external_id: (r.title or "").split(": ", 1)[-1] for r in rows}


def _contexts(
    ctx: JobContext,
    run: dict,
    todo: list[dict],
    stories: dict[str, rules.Story],
    deps: dict[str, dict],
    graph: dep.Graph,
    titles: dict[str, str],
) -> tuple[dict[str, rc.Outcome], rc.Stop | None]:
    """Each story's context outcome, in order, until something stops the model for the run. Stories after a
    `retry` stop are left for the retried job; after any other stop the caller settles the run."""
    model = run["model"] or {}
    off = model.get("rules_only") or model.get("degraded")
    principal = Principal(
        user_id=run["requested_by"], tenant_id=run["tenant_id"], roles=frozenset(run["requester_roles"])
    )
    out: dict[str, rc.Outcome] = {}
    if not off:
        try:
            rc.preflight()
        except rc.Stop as stop:
            return out, stop
    for p in todo:
        iid = p["issue_id"]
        if off:
            out[iid] = rc.not_checked(off["reason"])
            out[iid].failed = "degraded" in model
            continue
        if iid not in stories:
            out[iid] = rc.not_checked("The story's stored Jira record is not available")
            continue
        try:
            out[iid] = rc.check(
                principal,
                run["project_id"],
                stories[iid],
                rc.linked(deps[iid], graph.known, titles),
                ctx.trace_id,
            )
        except rc.Stop as stop:
            return out, stop
    return out, None


def _stopped(
    conn: Connection, job: dict, run: dict, stop: rc.Stop, model: dict, counts: dict, trace: str
) -> dict[str, Any] | None:
    """Settle what a stop means for the run (see app/readiness/context.py). Returns the job's result when the
    job ends here; None when the run goes on without the model (its state updated in `run`)."""
    if stop.mode == "revoked":
        _set(conn, run, counts=counts, model=model)
        return fail(conn, job, run, "ACCESS_REVOKED", stop.detail, trace)
    if stop.mode == "retry" and run["attempts"] < MODEL_RETRIES:
        _set(conn, run, counts=counts, model=model, attempts=run["attempts"] + 1)
        error = {"code": stop.code, "message": stop.detail[:300]}
        status = queue.retry(
            conn, job, error, after_s=queue.backoff_seconds(run["attempts"]), count_attempt=False
        )
        return {"retry": stop.code, "status": status}
    if stop.mode == "rules_only":
        model["rules_only"] = {"code": stop.code, "reason": RULES_ONLY_REASON.get(stop.code, stop.detail)}
    else:
        model["degraded"] = {
            "code": stop.code,
            "reason": f"The model stopped answering ({stop.code}): "
            "context not checked for the remaining stories",
        }
    _set(conn, run, counts=counts, model=model)
    run["model"] = model
    return None


@handler("readiness")
def run_readiness(ctx: JobContext) -> dict[str, Any]:
    job, trace = ctx.job, ctx.trace_id
    with tenant_session(ctx.tenant) as conn:
        run = _lock(conn, job["source_id"])
        if run is None or run["status"] not in ACTIVE:
            queue.finish(conn, job, {"skipped": "already settled"})
            return {"skipped": "already settled"}
        failed = _start(conn, job, run, trace)
        if failed is not None:
            return failed
        source = _source(conn, run)
        mapping = (source or {}).get("mapping")
        facts = [
            dict(r)
            for r in conn.execute(
                select(jira_issue_facts).where(jira_issue_facts.c.source_id == run["source_id"])
            ).mappings()
        ]
        states = _states(conn, run["source_id"])
        sprint = load_sprint(conn, run["sprint_id"])
    graph = dep.build(facts)
    scope_sprint = sprint["sprint_id"] if sprint else None
    store = blobs.get_store()
    written = 0
    while True:
        with tenant_session(ctx.tenant) as conn:
            queue.still_ours(conn, job)
            done = _done(conn, run["id"])
            todo = [p for p in run["pinned"] if p["issue_id"] not in done][:CHUNK]
            if not todo:
                break
            records = {p["issue_id"]: _record(store, conn, p) for p in todo}
            stories = {i: rules.story(r, mapping) for i, r in records.items() if r is not None}
            deps = {
                p["issue_id"]: dep.check(graph, p["issue_id"], p["key"], scope_sprint, states)[2]
                for p in todo
            }
            titles = _titles(conn, run, graph, deps)
        outcomes, stop = _contexts(ctx, run, todo, stories, deps, graph, titles)
        with tenant_session(ctx.tenant) as conn:
            queue.still_ours(conn, job)
            current = _lock(conn, run["id"])
            if current is None or current["status"] not in ACTIVE:
                queue.finish(conn, job, {"skipped": "already settled"})
                return {"skipped": "already settled"}
            counts, model = dict(current["counts"]), dict(current["model"])
            for p in todo:
                if p["issue_id"] not in outcomes:
                    continue
                o = outcomes[p["issue_id"]]
                result = assess(
                    records[p["issue_id"]], p, mapping, graph, scope_sprint, states, o.check, o.findings
                )
                if store_result(conn, run, p, result):
                    written += 1
                    counts["model_calls"] += o.calls
                    counts["findings_dropped"] += o.dropped
                    counts["context_not_checked"] += int(o.failed)
                    if o.model:
                        model["models"] = sorted({*model.get("models", []), o.model})
            if stop is not None:
                settled = _stopped(conn, job, current, stop, model, counts, trace)
                if settled is not None:
                    return settled
                model = current["model"]
            _set(conn, current, counts=counts, model=model)
            run.update(counts=counts, model=model)
    with tenant_session(ctx.tenant) as conn:
        run = _lock(conn, run["id"]) or run
        if run["status"] not in ACTIVE:
            queue.finish(conn, job, {"skipped": "already settled"})
            return {"skipped": "already settled"}
        counts = run["counts"] | _tally(conn, run["id"])
        status = "partial" if counts.get("context_not_checked") else "succeeded"
        _set(conn, run, status=status, counts=counts, finished_at=datetime.now(UTC))
        _event(conn, run, f"readiness.run.{status}", trace, {"counts": counts, "model": run["model"]})
        result = {"stories": len(run["pinned"]), "written": written, "status": status}
        queue.finish(conn, job, result)
    _log(run, status, counts)
    return result
