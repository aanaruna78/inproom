"""The `requirements` job (INPROOM-306 / story INPROOM-46): one per analysis.

1. The requester must still be allowed to edit requirements in the project (their tenant roles from when they
   asked, their memberships now), or the analysis fails with ACCESS_REVOKED.
2. While a pinned document's parse is pending, the analysis is `waiting` and the job comes back later with
   backoff; after `requirements_parse_wait_seconds` it fails with PARSE_TIMEOUT.
3. The model runs outside any transaction, as the requester (policy, budgets, keys, call ledger).
4. The results, the rule findings, the analysis' status and the job's completion commit together, guarded by
   the analysis row lock and the job lease: a rerun (worker restart, lost lease) never stores twice.
A refusal, a policy denial, an exhausted budget or no model fail the analysis with the gateway's code; nothing
partial is stored. Nothing here writes to Jira.
"""

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Connection, select, update

from app import audit
from app.api_errors import ApiError
from app.auth import Principal
from app.authz import policy
from app.authz.guard import member_roles
from app.db import tenant_session
from app.db_schema import projects, requirement_analyses, requirement_drafts
from app.models import tasks
from app.modules import models as model_runs
from app.requirements import analysis as an
from app.sync import queue
from app.sync.worker import JobContext, handler

log = logging.getLogger(__name__)
EDIT = "project.requirements.edit"
MAX_WAIT_STEP_S = 60


def _lock(conn: Connection, job: dict[str, Any]) -> dict[str, Any] | None:
    a = requirement_analyses.c
    row = conn.execute(select(requirement_analyses).where(a.id == job["source_id"]).with_for_update())
    found = row.mappings().first()
    return dict(found) if found else None


def requester(conn: Connection, row: dict[str, Any]) -> Principal | None:
    principal = Principal(
        user_id=row["requested_by"], tenant_id=row["tenant_id"], roles=frozenset(row["requester_roles"])
    )
    mine = member_roles(conn, row["tenant_id"], row["project_id"], row["requested_by"])
    if not policy.can_see_project(principal.roles, mine):
        return None
    if not policy.decide(principal.roles, mine, EDIT).allowed:
        return None
    return principal


def _set(conn: Connection, row: dict[str, Any], **values: Any) -> None:
    conn.execute(update(requirement_analyses).where(requirement_analyses.c.id == row["id"]).values(**values))


def _event(
    conn, row: dict[str, Any], action: str, trace: str, payload: dict[str, Any], outcome: str = "SUCCESS"
):
    audit.record(
        conn,
        queue.system_principal(row["tenant_id"]),
        action,
        "requirement_analysis",
        str(row["id"]),
        trace_id=trace,
        outcome=outcome,
        payload={
            "draft_id": str(row["draft_id"]),
            "revision": row["revision"],
            "requested_by": row["requested_by"],
        }
        | payload,
        project_id=row["project_id"],
    )


def fail(
    conn: Connection, job: dict[str, Any], row: dict[str, Any], code: str, message: str, trace: str, **extra
):
    error = {"code": code, "message": message[:500]} | extra
    _set(conn, row, status="failed", error=error, finished_at=datetime.now(UTC))
    _event(conn, row, "requirements.analysis.failed", trace, {"code": code}, outcome="FAILED")
    queue.finish(conn, job, {"failed": code})
    return {"failed": code}


@handler("requirements")
def run_analysis(ctx: JobContext) -> dict[str, Any]:
    job, trace = ctx.job, ctx.trace_id
    with tenant_session(ctx.tenant) as conn:
        row = _lock(conn, job)
        if row is None or row["status"] in ("succeeded", "failed"):
            queue.finish(conn, job, {"skipped": "already settled"})
            return {"skipped": "already settled"}
        principal = requester(conn, row)
        if principal is None:
            return fail(
                conn, job, row, "ACCESS_REVOKED", "The requester may no longer edit requirements", trace
            )
        project = dict(
            conn.execute(select(projects).where(projects.c.id == row["project_id"])).mappings().one()
        )
        if project["status"] == "ARCHIVED":
            return fail(conn, job, row, "PROJECT_ARCHIVED", "The project was archived", trace)
        draft = dict(
            conn.execute(select(requirement_drafts).where(requirement_drafts.c.id == row["draft_id"]))
            .mappings()
            .one()
        )
        rev = an.revision_row(conn, row["draft_id"], row["revision"])
        ev = an.gather(conn, ctx.tenant, project, rev)
        if ev.pending:
            waited = (datetime.now(UTC) - row["created_at"]).total_seconds()
            if waited >= an.parse_wait_seconds():
                return fail(
                    conn,
                    job,
                    row,
                    "PARSE_TIMEOUT",
                    f"{len(ev.pending)} document(s) were still not parsed after {int(waited)} s. Check "
                    "them on the sources page, then analyse again",
                    trace,
                    documents=ev.pending,
                )
            after = min(5 * 2 ** min(row["attempts"], 4), MAX_WAIT_STEP_S)
            _set(conn, row, status="waiting", attempts=row["attempts"] + 1)
            queue.retry(
                conn,
                job,
                {"code": "PARSE_PENDING", "message": f"{len(ev.pending)} document(s) still parsing"},
                after,
                False,
            )
            return {"waiting": ev.pending, "retry_after": after}
        _set(conn, row, status="running", started_at=datetime.now(UTC), attempts=row["attempts"] + 1)
        queue.still_ours(conn, job)
    # The model, outside any transaction. A crash here leaves `running`; the rerun calls again.
    reqs: list[dict[str, Any]] = []
    found = list(ev.findings)
    call_ids, model, redacted = [], None, 0
    try:
        for offset, chunk in an.batches(ev.items):
            sent, scrubbed = tasks.analyze_request(
                [{"heading": i["heading"], "text": i["text"]} for i in chunk]
            )
            out = model_runs.run_typed(
                principal,
                row["project_id"],
                tasks.REQUIREMENTS_ANALYZE,
                sent,
                tasks.AnalyzeOutput,
                tasks.analyze_check(len(chunk)),
                EDIT,
                trace,
                scrubbed,
            )
            call_ids.append(str(out.call_id))
            model, redacted = out.model, redacted + sum(out.redactions.values())
            got, flagged = an.accept(out.output, offset, ev.items)
            reqs.extend(got)
            found.extend(flagged)
    except ApiError as exc:
        with tenant_session(ctx.tenant) as conn:
            row = _lock(conn, job)
            if row is None or row["status"] != "running":
                queue.finish(conn, job, {"skipped": "already settled"})
                return {"skipped": "already settled"}
            hint = {"retryable": True} if exc.extra.get("retryable") else {}
            return fail(conn, job, row, exc.code, exc.detail or exc.title, trace, status=exc.status, **hint)
    with tenant_session(ctx.tenant) as conn:
        row = _lock(conn, job)
        if row is None or row["status"] != "running":  # another run settled it meanwhile
            queue.finish(conn, job, {"skipped": "already settled"})
            return {"skipped": "already settled"}
        n_reqs, n_findings = an.store(conn, row, reqs, found, rev["text"], ev.documents)
        _set(
            conn,
            row,
            status="succeeded",
            finished_at=datetime.now(UTC),
            error=None,
            model=model,
            call_id=uuid.UUID(call_ids[0]) if call_ids else None,
        )
        an.mark_draft_analyzed(conn, row)
        summary = {
            "requirements": n_reqs,
            "findings": n_findings,
            "calls": call_ids,
            "items": len(ev.items),
            "redactions": redacted,
            "stale_at_finish": draft["revision"] != row["revision"],
        }
        _event(conn, row, "requirements.analysis.succeeded", trace, summary)
        queue.finish(conn, job, summary)
    return summary
