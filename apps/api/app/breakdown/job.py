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
from app.breakdown import match as mt
from app.breakdown.seen import Seen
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


def _visible_node(seen: Seen, row: dict[str, Any]) -> dict[str, Any] | None:
    """A node as the requester may see it now, or None when nothing of it may be shown: written from a hidden
    source and not by a person (INPROOM-318)."""
    shown = seen.node(row, row.get("field_origins") or {})
    if shown["withheld"] and row.get("origin") != "user":
        return None
    return shown


def _tree_titles(conn: Connection, run: dict[str, Any], seen: Seen) -> list[str]:
    """Titles already in the tree or pending, as the requester may see them now (INPROOM-318): a title written
    from a hidden source is never model context."""
    nodes = [
        shown["title"]
        for r in conn.execute(
            select(breakdown_nodes).where(
                breakdown_nodes.c.tree_id == run["tree_id"], breakdown_nodes.c.removed_at.is_(None)
            )
        ).mappings()
        if not (shown := seen.node(dict(r), r["field_origins"] or {}))["withheld"] or r["origin"] == "user"
    ]
    pending = conn.execute(
        select(breakdown_suggestions.c.payload).where(
            breakdown_suggestions.c.tree_id == run["tree_id"],
            breakdown_suggestions.c.state == "pending",
            breakdown_suggestions.c.kind == "child",
            breakdown_suggestions.c.run_id != run["id"],
        )
    ).scalars()
    return [*nodes, *(p["title"] for p in pending if seen.payload(p)[1] is None)]


def _covered(conn: Connection, run: dict[str, Any]) -> set[int]:
    """Requirement numbers of the run's baseline that a Story or Subtask already delivers (an Epic only
    groups them)."""
    out: set[int] = set()
    for refs in conn.execute(
        select(breakdown_nodes.c.source_refs).where(
            breakdown_nodes.c.tree_id == run["tree_id"],
            breakdown_nodes.c.kind != "epic",
            breakdown_nodes.c.removed_at.is_(None),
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
    if key.startswith("match"):
        return prepare_match(conn, run, project, target, int(key.split(":")[1]))
    if key == "outline":
        visible, excluded = baseline_requirements(conn, project, run["baseline_id"])
        if run["action"] == "suggest_missing":
            covered = _covered(conn, run)
            visible = [r for r in visible if r["n"] not in covered]
        sent, scrubbed = gen.outline_request(
            project["mode"], visible, _tree_titles(conn, run, Seen(conn, project))
        )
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
    seen = Seen(conn, project)  # INPROOM-318: context, like evidence, is only what the requester may see now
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
            parent = _visible_node(seen, parent)
            if parent is not None:
                parent["summary"] = (parent["fields"] or {}).get("description") or ""
        siblings = [
            shown["title"]
            for r in conn.execute(
                select(breakdown_nodes).where(
                    breakdown_nodes.c.tree_id == run["tree_id"],
                    breakdown_nodes.c.parent_id == node["parent_id"]
                    if node["parent_id"]
                    else breakdown_nodes.c.parent_id.is_(None),
                    breakdown_nodes.c.id != node["id"],
                    breakdown_nodes.c.removed_at.is_(None),
                )
            ).mappings()
            if (shown := _visible_node(seen, dict(r))) is not None
        ]
        hidden = seen.why_not(node["source_refs"] or [])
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
            shown, reason = seen.payload(p)
            parent = (
                None
                if reason
                else {"kind": p["kind"], "title": p["title"], "summary": p["fields"].get("description") or ""}
            )
        elif sug["node_id"]:
            pn = (
                conn.execute(select(breakdown_nodes).where(breakdown_nodes.c.id == sug["node_id"]))
                .mappings()
                .one()
            )
            pv = _visible_node(seen, dict(pn))
            parent = (
                {"kind": pv["kind"], "title": pv["title"], "summary": (pv["fields"] or {}).get("description")}
                if pv is not None
                else None
            )
        siblings = []
        hidden = seen.payload(sug["payload"])[1] or sug["state"] != "pending"  # rejected meanwhile: skip
        refs = [r["requirement_n"] for r in sug["payload"]["source_refs"]]
        baseline = run["baseline_id"]
        child_kind = "subtask" if run["options"].get("include_subtasks") else None
    visible, excluded = baseline_requirements(conn, project, baseline)
    if hidden or {e["n"] for e in excluded} & set(refs):
        # written from a source the requester may no longer see: its title and fields are withheld from
        # readers (seen.py), so they are not sent to the model either; the step adds nothing
        return {
            "task": gen.BREAKDOWN_DETAIL,
            "no_call": True,
            "withheld": True,
            "excluded": excluded,
            "empty": False,
            "baseline": baseline,
            "child_kind": child_kind,
        }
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
    if key.startswith("match"):
        return store_match(conn, run, prepared, out, model)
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
    if prepared.get("withheld"):
        return added
    _, kind_of, ident = key.split(":")
    fields = gen.grounded(out.fields)
    baseline = prepared["baseline"]
    if kind_of == "s":  # complete the suggested Story in place
        sug = dict(conn.execute(select(breakdown_suggestions).where(s.id == ident)).mappings().one())
        if sug["state"] != "pending":  # INPROOM-319: a decided suggestion never changes afterwards
            return added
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
    existing = (  # INPROOM-320: the node's children by normalized title, to reconcile instead of duplicating
        {
            mt.norm(r["title"]): dict(r)
            for r in conn.execute(
                select(breakdown_nodes).where(
                    breakdown_nodes.c.parent_id == parent_cols["node_id"],
                    breakdown_nodes.c.removed_at.is_(None),
                )
            ).mappings()
        }
        if "node_id" in parent_cols
        else {}
    )
    for i, child in enumerate(out.children if child_kind else []):
        cfields: dict[str, Any] = {"description": child.summary}
        if child.done_criteria:
            cfields["done_criteria"] = gen.grounded_items(child.done_criteria)
        crefs = _refs(baseline, [*child.cites, *gen.cited(cfields)])  # what its criteria cite, too
        same = existing.pop(mt.norm(child.title), None)
        if same is not None:  # the child exists: only what changed, as a reviewable patch on it
            patch = gen.patch_of(same, cfields)
            if patch["after"]:
                _add(
                    conn,
                    run,
                    key,
                    "patch",
                    patch | {"model": model, "source_refs": crefs},
                    node_id=same["id"],
                    based_on_version=same["version"],
                )
            continue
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


# ---------------------------------------------------------------- MIGRATION matching (INPROOM-315)


def _match_targets(conn: Connection, run: dict[str, Any]) -> list[dict[str, Any]]:
    """What the run matches, in a stable order: for a `match` run the tree's Epics and Stories without a
    decision (or the one node asked for); otherwise the Epics and Stories this run proposed."""
    if run["action"] == "match":
        n = breakdown_nodes.c
        stmt = select(breakdown_nodes).where(
            n.tree_id == run["tree_id"], n.kind.in_(("epic", "story")), n.removed_at.is_(None)
        )
        if run["node_id"]:
            stmt = stmt.where(n.id == run["node_id"])
        rows = [dict(r) for r in conn.execute(stmt.order_by(n.created_at, n.id)).mappings()]
        if not run["node_id"]:
            rows = [r for r in rows if mt.needs_match(r["match"])]
        seen = Seen(conn, _project(conn, run))  # INPROOM-318: nothing written from a hidden source is matched
        rows = [v for r in rows if (v := _visible_node(seen, r)) is not None]
        return [
            {
                "ref": ("node", r["id"]),
                "kind": r["kind"],
                "title": r["title"],
                "summary": (r["fields"] or {}).get("description") or r["original_description"],
                "parent": ("node", r["parent_id"]) if r["parent_id"] else None,
            }
            for r in rows
        ]
    s = breakdown_suggestions.c
    rows = [
        dict(r)
        for r in conn.execute(
            select(breakdown_suggestions)
            .where(s.run_id == run["id"], s.kind == "child", s.state == "pending")
            .order_by(s.created_at, s.id)
        ).mappings()
    ]
    out = []
    seen = Seen(conn, _project(conn, run))
    for r in rows:
        if r["payload"]["kind"] not in ("epic", "story") or seen.payload(r["payload"])[1]:
            continue
        parent = None
        if r["parent_suggestion_id"]:
            parent = ("suggestion", r["parent_suggestion_id"])
        elif r["node_id"]:
            parent = ("node", r["node_id"])
        out.append(
            {
                "ref": ("suggestion", r["id"]),
                "kind": r["payload"]["kind"],
                "title": r["payload"]["title"],
                "summary": (r["payload"]["fields"] or {}).get("description") or "",
                "parent": parent,
            }
        )
    return out


def _parent_key(conn: Connection, parent: tuple[str, Any] | None) -> str | None:
    """The Jira key the item's parent is (or is proposed to be) matched to."""
    if parent is None:
        return None
    table = breakdown_nodes if parent[0] == "node" else breakdown_suggestions
    m = conn.execute(select(table.c.match).where(table.c.id == parent[1])).scalar()
    if not m:
        return None
    if parent[0] == "node":
        return m.get("jira_key") if m.get("decision") in ("reuse", "update") else None
    return m.get("jira_key") if m.get("classification") in ("reuse", "update") else None


def prepare_match(
    conn: Connection, run: dict[str, Any], project: dict[str, Any], target: dict[str, Any] | None, offset: int
) -> dict:
    """Phase one of a match step, inside the transaction: the batch, and whether it can be trusted now."""
    every = _match_targets(conn, run)
    batch = every[offset : offset + mt.BATCH]
    blockers = mt.freshness(conn, project, target)
    return {
        "task": mt.BREAKDOWN_MATCH,
        "match": True,
        "batch": batch,
        "more": offset + mt.BATCH < len(every),
        "offset": offset,
        "blockers": blockers,
        "source_id": target["source_id"] if target else None,
        "excluded": run["progress"].get("excluded", []),
        "empty": False,
        "no_call": True,  # until candidates say otherwise
    }


def embed_titles(tenant: Any, project: dict[str, Any], titles: list[str], trace: str) -> list | None:
    """Query vectors for the titles, outside any transaction; None when the policy or the embedder says no
    (matching then uses keyword search and title overlap only)."""
    from app.connectors.base import RateLimited
    from app.content.embeddings import EmbeddingRejected, EmbeddingUnavailable, embedder_allowed
    from app.models.contract import ModelError
    from app.modules.embedding_keys import embed
    from app.modules.model_policy import effective

    if not titles:
        return None
    with tenant_session(tenant) as conn:
        if not embedder_allowed(effective(conn, tenant, project)):
            return None
    try:
        embedder, vectors, _ = embed(tenant, project["id"], titles, "query", trace)
    except (ModelError, RateLimited, EmbeddingUnavailable, EmbeddingRejected) as exc:
        log.info("breakdown matching without semantic search: %s", type(exc).__name__)
        return None
    return [(embedder, v) for v in vectors]


def with_candidates(conn: Connection, project: dict[str, Any], prepared: dict, vectors: list | None) -> dict:
    """Phase two, inside a transaction: each item's candidates, and the model request when any has some."""
    items = []
    if not prepared["blockers"]:
        pools = {k: mt.allowed_rows(conn, project, k) for k in ("epic", "story")}
        for i, target in enumerate(prepared["batch"], start=1):
            rows = pools[target["kind"]]
            hits = mt.searched(
                conn,
                project,
                prepared["source_id"],
                target["title"],
                vectors[i - 1] if vectors else None,
            )
            parent_key = _parent_key(conn, target["parent"])
            under = [r for r in rows if parent_key and r["parent_key"] == parent_key]
            others = [r for r in rows if not (parent_key and r["parent_key"] == parent_key)]
            chosen = (mt.rank(target["title"], under, hits) + mt.rank(target["title"], others, hits))[
                : mt.MAX_CANDIDATES
            ]
            items.append(
                {
                    "id": i,
                    "kind": target["kind"],
                    "title": target["title"],
                    "summary": target["summary"],
                    "candidates": [mt.candidate_body(j, r) for j, r in enumerate(chosen, start=1)],
                }
            )
    asked = [i for i in items if i["candidates"]]
    prepared = prepared | {"items": items, "no_call": not asked}
    if asked:
        sent, scrubbed = mt.match_request(asked)
        prepared |= {
            "sent": sent,
            "scrubbed": scrubbed,
            "output": mt.MatchOutput,
            "check": mt.match_check(asked),
        }
    return prepared


def store_match(
    conn: Connection, run: dict[str, Any], prepared: dict, out: Any, model: dict | None
) -> list[dict]:
    answers = {m.item: m for m in out.matches} if out is not None else {}
    items = prepared.get("items") or [None] * len(prepared["batch"])
    for target, item in zip(prepared["batch"], items, strict=True):
        if prepared["blockers"]:
            result = mt.unverified(prepared["blockers"])
        else:
            result = mt.settle(item, answers.get(item["id"]) if item["candidates"] else None, model)
        kind, ident = target["ref"]
        table = breakdown_nodes if kind == "node" else breakdown_suggestions
        conn.execute(update(table).where(table.c.id == ident).values(match=result))
    if prepared["more"]:
        return [{"key": f"match:{prepared['offset'] + mt.BATCH}", "state": "todo"}]
    return []


# ---------------------------------------------------------------- the handler


class _NoCall(Exception):
    """A step that needs no model call (a match batch with no candidates, or one that cannot be trusted)."""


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
    if prepared.get("match"):  # candidates need a query embedding first, made outside any transaction
        titles = [t["title"] for t in prepared["batch"]]
        vectors = None if prepared["blockers"] else embed_titles(ctx.tenant, project, titles, trace)
        with tenant_session(ctx.tenant) as conn:
            prepared = with_candidates(conn, project, prepared, vectors)
    try:
        if prepared.get("no_call"):
            raise _NoCall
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
    except _NoCall:
        out = None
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
    model = (
        {
            "task": prepared["task"].name,
            "prompt_version": prepared["task"].prompt_version,
            "model": out.model,
            "call_id": str(out.call_id),
        }
        if out is not None
        else None
    )
    with tenant_session(ctx.tenant) as conn:
        run = _lock(conn, job["source_id"])
        if run is None or run["status"] != "running":
            queue.finish(conn, job, {"skipped": "already settled"})
            return {"skipped": "already settled"}
        if _next(run) is None or _next(run)["key"] != step["key"]:  # another execution did this step
            queue.finish(conn, job, {"skipped": "step done"})
            return {"skipped": "step done"}
        added = store(conn, run, step, prepared, out.output if out else None, model)
        steps = [s | {"state": "done"} if s["key"] == step["key"] else s for s in run["steps"]] + added
        if (  # a MIGRATION project matches what the run proposed against Jira, once everything is proposed
            project["mode"] == "MIGRATION"
            and run["action"] != "match"
            and all(s["state"] == "done" for s in steps)
            and not any(s["key"].startswith("match") for s in steps)
        ):
            steps.append({"key": "match:0", "state": "todo"})
        done = sum(1 for s in steps if s["state"] == "done")
        progress = conn.execute(
            select(breakdown_runs.c.progress).where(breakdown_runs.c.id == run["id"])
        ).scalar_one()
        _set(
            conn,
            run,
            steps=steps,
            progress=progress | {"done": done, "total": len(steps)},
            calls=[*run["calls"], {"step": step["key"]} | model] if model else run["calls"],
        )
        queue.enqueue(conn, run["tenant_id"], run["project_id"], "breakdown", run["id"], "manual")
        queue.finish(conn, job, {"step": step["key"], "added": len(added)})
        return {"step": step["key"], "added": len(added)}
