"""The `breakdown` job (INPROOM-314 / story INPROOM-47): one run, one model call per job execution.

A run is a list of steps (`outline`, `detail:n:<node>` for an existing node, `detail:s:<suggestion>` for a
suggested Story). Each execution:
1. checks the requester may still edit requirements here (ACCESS_REVOKED otherwise) and the project is open;
2. gathers the step's evidence: only baseline requirements whose sources the requester may see now (hidden
   ones are left out and listed in the run's progress as `excluded`);
3. calls the model outside any transaction, as the requester (policy, budgets, keys, call ledger);
4. under the run's row lock and the job lease, replaces the step's own pending suggestions (a retried step
   never adds a second copy), marks the step done, adds the steps it implies, and queues the next execution
   or settles the run.
A refusal, an invalid answer after the repair, an outage or no model fail the run with the gateway's code;
the suggestions of completed steps stay. Nothing here writes to Jira.
"""

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Connection, select, update

from app import audit
from app.api_errors import ApiError
from app.breakdown import generate as gen
from app.breakdown.validate import PUBLISHER_FILLS, issue_type_for
from app.db import tenant_session
from app.db_schema import (
    breakdown_nodes,
    breakdown_runs,
    breakdown_suggestions,
    projects,
    requirement_baselines,
)
from app.modules import models as model_runs
from app.requirements import analysis as an
from app.requirements.job import requester
from app.sync import queue
from app.sync.worker import JobContext, handler

log = logging.getLogger(__name__)
EDIT = "project.requirements.edit"
MAX_EVIDENCE = 80


# ---------------------------------------------------------------- evidence


def baseline_requirements(
    conn: Connection, project: dict[str, Any], baseline_id: Any
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(visible requirements {n, kind, text}, excluded {n, reason}) of a baseline, by the same rule as every
    other content read: a requirement citing a source the reader may not see now is left out."""
    if baseline_id is None:
        return [], []
    row = (
        conn.execute(
            select(requirement_baselines).where(
                requirement_baselines.c.id == baseline_id, requirement_baselines.c.project_id == project["id"]
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return [], []
    seen = an.Visibility(conn, project["tenant_id"], project)
    visible, excluded = [], []
    for r in row["requirements"]:
        reasons = [x for x in (seen.why_not(a) for a in r.get("anchors") or []) if x]
        if reasons:
            excluded.append({"n": r["n"], "reason": reasons[0]})
        else:
            visible.append({"n": r["n"], "kind": r["kind"], "text": r["text"]})
    return visible, excluded


def required_fields(target: dict[str, Any] | None, kind: str) -> list[dict[str, Any]]:
    """Fields the target Jira project requires on create for this kind that the publisher does not fill."""
    if not target or not target.get("schema"):
        return []
    itype = issue_type_for(kind, target)
    meta = next(
        (c for c in target["schema"].get("create_fields") or [] if itype and c["id"] == itype["id"]), None
    )
    if not meta or meta.get("unavailable"):
        return []
    return [
        {"id": f["id"], "name": f["name"]}
        for f in meta["fields"]
        if f["required"] and not f["has_default"] and f["id"] not in PUBLISHER_FILLS
    ]


# ---------------------------------------------------------------- run bookkeeping


def _lock(conn: Connection, run_id: Any) -> dict[str, Any] | None:
    row = (
        conn.execute(select(breakdown_runs).where(breakdown_runs.c.id == run_id).with_for_update())
        .mappings()
        .first()
    )
    return dict(row) if row else None


def _set(conn: Connection, run: dict[str, Any], **values: Any) -> None:
    conn.execute(update(breakdown_runs).where(breakdown_runs.c.id == run["id"]).values(**values))


def _event(conn, run: dict[str, Any], action: str, trace: str, payload: dict, outcome: str = "SUCCESS"):
    audit.record(
        conn,
        queue.system_principal(run["tenant_id"]),
        action,
        "breakdown_run",
        str(run["id"]),
        trace_id=trace,
        outcome=outcome,
        payload={"action": run["action"], "requested_by": run["requested_by"]} | payload,
        project_id=run["project_id"],
    )


def fail(
    conn: Connection, job: dict[str, Any], run: dict[str, Any], code: str, message: str, trace: str, **extra
):
    error = {"code": code, "message": message[:500]} | extra
    _set(conn, run, status="failed", error=error, finished_at=datetime.now(UTC))
    _event(conn, run, "breakdown.run.failed", trace, {"code": code}, outcome="FAILED")
    queue.finish(conn, job, {"failed": code})
    return {"failed": code}


def _next(run: dict[str, Any]) -> dict[str, Any] | None:
    return next((s for s in run["steps"] if s["state"] != "done"), None)


# ---------------------------------------------------------------- what each step asks


def _project(conn: Connection, run: dict[str, Any]) -> dict[str, Any]:
    return dict(conn.execute(select(projects).where(projects.c.id == run["project_id"])).mappings().one())


def _tree_titles(conn: Connection, run: dict[str, Any]) -> list[str]:
    nodes = conn.execute(
        select(breakdown_nodes.c.title).where(breakdown_nodes.c.tree_id == run["tree_id"])
    ).scalars()
    pending = conn.execute(
        select(breakdown_suggestions.c.payload).where(
            breakdown_suggestions.c.tree_id == run["tree_id"],
            breakdown_suggestions.c.state == "pending",
            breakdown_suggestions.c.kind == "child",
            breakdown_suggestions.c.run_id != run["id"],
        )
    ).scalars()
    return [*nodes, *(p["title"] for p in pending)]


def _covered(conn: Connection, run: dict[str, Any]) -> set[int]:
    """Requirement numbers of the run's baseline that a Story or Subtask already delivers (an Epic only
    groups them)."""
    out: set[int] = set()
    for refs in conn.execute(
        select(breakdown_nodes.c.source_refs).where(
            breakdown_nodes.c.tree_id == run["tree_id"], breakdown_nodes.c.kind != "epic"
        )
    ).scalars():
        out.update(
            r["requirement_n"] for r in refs or [] if str(r.get("baseline_id")) == str(run["baseline_id"])
        )
    return out


def prepare(
    conn: Connection, run: dict[str, Any], step: dict[str, Any], target: dict[str, Any] | None
) -> dict:
    """The model request for a step, built inside the transaction; the call itself happens outside it."""
    project = _project(conn, run)
    key = step["key"]
    if key == "outline":
        visible, excluded = baseline_requirements(conn, project, run["baseline_id"])
        if run["action"] == "suggest_missing":
            covered = _covered(conn, run)
            visible = [r for r in visible if r["n"] not in covered]
        sent, scrubbed = gen.outline_request(project["mode"], visible, _tree_titles(conn, run))
        return {
            "task": gen.BREAKDOWN_OUTLINE,
            "sent": sent,
            "scrubbed": scrubbed,
            "output": gen.OutlineOutput,
            "check": gen.outline_check({r["n"] for r in visible}),
            "excluded": excluded,
            "empty": not visible,
        }
    _, kind_of, ident = key.split(":")
    if kind_of == "n":  # an existing node
        node = dict(
            conn.execute(select(breakdown_nodes).where(breakdown_nodes.c.id == ident)).mappings().one()
        )
        parent = None
        if node["parent_id"]:
            parent = dict(
                conn.execute(select(breakdown_nodes).where(breakdown_nodes.c.id == node["parent_id"]))
                .mappings()
                .one()
            )
            parent["summary"] = (parent["fields"] or {}).get("description") or ""
        siblings = [
            t
            for t in conn.execute(
                select(breakdown_nodes.c.title).where(
                    breakdown_nodes.c.tree_id == run["tree_id"],
                    breakdown_nodes.c.parent_id == node["parent_id"]
                    if node["parent_id"]
                    else breakdown_nodes.c.parent_id.is_(None),
                    breakdown_nodes.c.id != node["id"],
                )
            ).scalars()
        ]
        refs = [r["requirement_n"] for r in node["source_refs"] or []]
        baseline = run["baseline_id"] or next((r["baseline_id"] for r in node["source_refs"] or []), None)
        wants_children = run["action"] == "expand" or run["options"].get("include_children")
        child_kind = gen.CHILD_KIND[node["kind"]] if wants_children else None
    else:  # a Story this run suggested
        sug = dict(
            conn.execute(select(breakdown_suggestions).where(breakdown_suggestions.c.id == ident))
            .mappings()
            .one()
        )
        node = {
            "kind": sug["payload"]["kind"],
            "title": sug["payload"]["title"],
            "original_description": "",
            "fields": sug["payload"]["fields"],
        }
        parent = None
        if sug["parent_suggestion_id"]:
            p = conn.execute(
                select(breakdown_suggestions.c.payload).where(
                    breakdown_suggestions.c.id == sug["parent_suggestion_id"]
                )
            ).scalar_one()
            parent = {"kind": p["kind"], "title": p["title"], "summary": p["fields"].get("description") or ""}
        elif sug["node_id"]:
            pn = (
                conn.execute(select(breakdown_nodes).where(breakdown_nodes.c.id == sug["node_id"]))
                .mappings()
                .one()
            )
            parent = {
                "kind": pn["kind"],
                "title": pn["title"],
                "summary": (pn["fields"] or {}).get("description"),
            }
        siblings = []
        refs = [r["requirement_n"] for r in sug["payload"]["source_refs"]]
        baseline = run["baseline_id"]
        child_kind = "subtask" if run["options"].get("include_subtasks") else None
    visible, excluded = baseline_requirements(conn, project, baseline)
    chosen = [r for r in visible if r["n"] in refs] if refs else visible[:MAX_EVIDENCE]
    evidence = [{"id": r["n"], "text": r["text"]} for r in chosen]
    author = " ".join(x for x in (node["title"], node.get("original_description") or "") if x).strip()
    if kind_of == "n" and node.get("origin") == "user":
        evidence.insert(0, {"id": gen.AUTHOR, "text": author})
    sent, scrubbed = gen.detail_request(
        node, parent, siblings, evidence, required_fields(target, node["kind"]), child_kind
    )
    return {
        "task": gen.BREAKDOWN_DETAIL,
        "sent": sent,
        "scrubbed": scrubbed,
        "output": gen.DetailOutput,
        "check": gen.detail_check({e["id"] for e in evidence}, child_kind),
        "excluded": excluded,
        "empty": False,
        "baseline": baseline,
        "child_kind": child_kind,
    }


# ---------------------------------------------------------------- what each step stores


def _refs(baseline: Any, cites: list[int]) -> list[dict[str, Any]]:
    return [{"baseline_id": str(baseline), "requirement_n": n} for n in sorted(set(cites)) if n != gen.AUTHOR]


def _add(conn: Connection, run: dict[str, Any], step: str, kind: str, payload: dict, **cols: Any) -> Any:
    from sqlalchemy import insert

    return conn.execute(
        insert(breakdown_suggestions)
        .values(
            tenant_id=run["tenant_id"],
            run_id=run["id"],
            tree_id=run["tree_id"],
            step=step,
            kind=kind,
            payload=payload,
            **cols,
        )
        .returning(breakdown_suggestions.c.id)
    ).scalar_one()


def _child(kind: str, title: str, fields: dict, refs: list[dict], model: dict, basis: str) -> dict[str, Any]:
    return {
        "kind": kind,
        "title": title.strip()[:300],
        "fields": fields,
        "source_refs": refs,
        "model": model,
        "basis": basis,
    }


def store(
    conn: Connection, run: dict[str, Any], step: dict[str, Any], prepared: dict, out: Any, model: dict
) -> list[dict]:
    """Write the step's suggestions; return the steps it adds."""
    key = step["key"]
    s = breakdown_suggestions.c
    conn.execute(  # a retried step supersedes its own earlier output
        update(breakdown_suggestions)
        .where(s.run_id == run["id"], s.step == key, s.state == "pending")
        .values(state="superseded")
    )
    added: list[dict] = []
    if key == "outline":
        for i, epic in enumerate(out.epics):
            refs = _refs(run["baseline_id"], [*epic.cites, *(n for st in epic.stories for n in st.cites)])
            fields = {"description": epic.summary, "goal": epic.summary}
            epic_id = _add(
                conn,
                run,
                key,
                "child",
                _child(
                    "epic", epic.title, fields, refs, model, ",".join(str(r["requirement_n"]) for r in refs)
                ),
                position=i,
            )
            for j, story in enumerate(epic.stories):
                srefs = _refs(run["baseline_id"], story.cites)
                sfields: dict[str, Any] = {"description": story.summary}
                if story.depends_on:
                    sfields["dependencies"] = [
                        {"text": d[:2000], "cites": [], "assumption": False} for d in story.depends_on
                    ]
                sid = _add(
                    conn,
                    run,
                    key,
                    "child",
                    _child(
                        "story",
                        story.title,
                        sfields,
                        srefs,
                        model,
                        ",".join(str(r["requirement_n"]) for r in srefs),
                    ),
                    parent_suggestion_id=epic_id,
                    position=j,
                )
                added.append({"key": f"detail:s:{sid}", "state": "todo"})
        uncovered = [u.model_dump() for u in out.uncovered]
        _set(conn, run, progress=run["progress"] | {"uncovered": uncovered})
        return added
    _, kind_of, ident = key.split(":")
    fields = gen.grounded(out.fields)
    baseline = prepared["baseline"]
    if kind_of == "s":  # complete the suggested Story in place
        sug = dict(conn.execute(select(breakdown_suggestions).where(s.id == ident)).mappings().one())
        payload = sug["payload"] | {
            "fields": sug["payload"]["fields"] | fields,
            "source_refs": _refs(
                baseline, [r["requirement_n"] for r in sug["payload"]["source_refs"]] + gen.cited(fields)
            ),
            "model": model,
            "detailed": True,
        }
        conn.execute(update(breakdown_suggestions).where(s.id == ident).values(payload=payload))
        parent_cols = {"parent_suggestion_id": ident}
        child_kind = prepared["child_kind"]
    else:
        node = dict(
            conn.execute(select(breakdown_nodes).where(breakdown_nodes.c.id == ident)).mappings().one()
        )
        patch = gen.patch_of(node, fields)
        if patch["after"]:
            _add(
                conn,
                run,
                key,
                "patch",
                patch | {"model": model, "source_refs": _refs(baseline, gen.cited(fields))},
                node_id=node["id"],
                based_on_version=node["version"],
            )
        parent_cols = {"node_id": node["id"]}
        child_kind = prepared["child_kind"]
    for i, child in enumerate(out.children if child_kind else []):
        cfields: dict[str, Any] = {"description": child.summary}
        if child.done_criteria:
            cfields["done_criteria"] = [c.model_dump() for c in child.done_criteria]
        crefs = _refs(baseline, child.cites)
        cid = _add(
            conn,
            run,
            key,
            "child",
            _child(
                child_kind,
                child.title,
                cfields,
                crefs,
                model,
                ",".join(str(r["requirement_n"]) for r in crefs) or child.title.lower(),
            ),
            position=i,
            **parent_cols,
        )
        if (
            child_kind == "story" and run["action"] == "expand"
        ):  # an expanded Epic's Stories get specified too
            added.append({"key": f"detail:s:{cid}", "state": "todo"})
    return added


# ---------------------------------------------------------------- the handler


@handler("breakdown")
def run_breakdown(ctx: JobContext) -> dict[str, Any]:
    from app.modules.breakdown import load_tree, target_of

    job, trace = ctx.job, ctx.trace_id
    with tenant_session(ctx.tenant) as conn:
        run = _lock(conn, job["source_id"])
        if run is None or run["status"] in ("succeeded", "failed"):
            queue.finish(conn, job, {"skipped": "already settled"})
            return {"skipped": "already settled"}
        principal = requester(conn, run)
        if principal is None:
            return fail(
                conn, job, run, "ACCESS_REVOKED", "The requester may no longer edit requirements", trace
            )
        project = _project(conn, run)
        if project["status"] == "ARCHIVED":
            return fail(conn, job, run, "PROJECT_ARCHIVED", "The project was archived", trace)
        step = _next(run)
        if step is None:
            _set(conn, run, status="succeeded", finished_at=datetime.now(UTC), error=None)
            _event(conn, run, "breakdown.run.succeeded", trace, {"steps": len(run["steps"])})
            queue.finish(conn, job, {"succeeded": True})
            return {"succeeded": True}
        tree = load_tree(conn, run["project_id"])
        target = target_of(conn, project, tree["jira_source_id"] if tree else None)
        prepared = prepare(conn, run, step, target)
        progress = run["progress"] | {"excluded": prepared["excluded"]}
        if prepared["empty"]:
            return fail(
                conn,
                job,
                run,
                "NOTHING_TO_BREAK_DOWN",
                "The baseline has no requirement the requester may see that no node covers yet",
                trace,
                excluded=prepared["excluded"],
            )
        _set(
            conn,
            run,
            status="running",
            started_at=run["started_at"] or datetime.now(UTC),
            attempts=run["attempts"] + 1,
            progress=progress,
        )
        queue.still_ours(conn, job)
    try:
        out = model_runs.run_typed(
            principal,
            run["project_id"],
            prepared["task"],
            prepared["sent"],
            prepared["output"],
            prepared["check"],
            EDIT,
            trace,
            prepared["scrubbed"],
        )
    except ApiError as exc:
        with tenant_session(ctx.tenant) as conn:
            run = _lock(conn, job["source_id"])
            if run is None or run["status"] != "running":
                queue.finish(conn, job, {"skipped": "already settled"})
                return {"skipped": "already settled"}
            hint = {"retryable": True} if exc.extra.get("retryable") else {}
            return fail(
                conn,
                job,
                run,
                exc.code,
                exc.detail or exc.title,
                trace,
                status=exc.status,
                step=step["key"],
                **hint,
            )
    model = {
        "task": prepared["task"].name,
        "prompt_version": prepared["task"].prompt_version,
        "model": out.model,
        "call_id": str(out.call_id),
    }
    with tenant_session(ctx.tenant) as conn:
        run = _lock(conn, job["source_id"])
        if run is None or run["status"] != "running":
            queue.finish(conn, job, {"skipped": "already settled"})
            return {"skipped": "already settled"}
        if _next(run) is None or _next(run)["key"] != step["key"]:  # another execution did this step
            queue.finish(conn, job, {"skipped": "step done"})
            return {"skipped": "step done"}
        added = store(conn, run, step, prepared, out.output, model)
        steps = [s | {"state": "done"} if s["key"] == step["key"] else s for s in run["steps"]] + added
        done = sum(1 for s in steps if s["state"] == "done")
        progress = conn.execute(
            select(breakdown_runs.c.progress).where(breakdown_runs.c.id == run["id"])
        ).scalar_one()
        _set(
            conn,
            run,
            steps=steps,
            progress=progress | {"done": done, "total": len(steps)},
            calls=[*run["calls"], {"step": step["key"]} | model],
        )
        queue.enqueue(conn, run["tenant_id"], run["project_id"], "breakdown", run["id"], "manual")
        queue.finish(conn, job, {"step": step["key"], "added": len(added)})
        return {"step": step["key"], "added": len(added)}
