"""Breakdown generation runs and the decisions on what they suggest (INPROOM-314 / story INPROOM-47).

`POST …/breakdown/runs` queues a `breakdown` job (app/breakdown/job.py): generate a tree from an approved
baseline, expand an Epic or a Story, regenerate one node (optionally with its children), or suggest what the
baseline still lacks. Runs never change the tree: they write suggestions. A person accepts or rejects each
proposed child (with its descendants) and each proposed field; a field a person set is never preselected, and
the author's original description never changes. Nothing here writes to Jira.
"""

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Header, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Connection, func, insert, select, update

from app.api_errors import ApiError, conflict, precondition_failed, unprocessable
from app.auth import CurrentPrincipal, Principal
from app.authz import authorize
from app.breakdown import plan as write_plan
from app.breakdown.contract import FIELD_NAMES
from app.breakdown.job import baseline_requirements
from app.breakdown.seen import Seen
from app.breakdown.validate import validate
from app.db import tenant_session
from app.db_schema import breakdown_nodes, breakdown_runs, breakdown_suggestions, requirement_baselines
from app.idempotency import request_fingerprint, run_idempotent
from app.modules.breakdown import (
    BASE,
    EDIT,
    PROBLEM,
    Run,
    Suggestion,
    _record,
    _writable,
    check_parent,
    ensure_editable,
    ensure_tree,
    load_node,
    load_tree,
    suggestion_body,
    target_of,
    write_revision,
)
from app.modules.settings import parse_if_match
from app.sync import queue

router = APIRouter(tags=["breakdown"])


class RunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["generate", "expand", "regenerate", "suggest_missing", "match"]
    baseline_id: uuid.UUID | None = None
    node_id: uuid.UUID | None = None
    include_children: bool = False  # regenerate: propose its children again too
    include_subtasks: bool = False  # generate: propose Subtasks for each Story


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["accept", "reject"]
    fields: Annotated[list[str], Field(max_length=len(FIELD_NAMES))] | None = (
        None  # patch: which; default all AI
    )
    include_children: bool = True  # child: its descendants too


def _run_body(row: dict[str, Any]) -> dict[str, Any]:
    return Run(**{k: row[k] for k in Run.model_fields}).model_dump(mode="json")


def _baseline(conn: Connection, project_id: uuid.UUID, baseline_id: uuid.UUID | None) -> dict[str, Any]:
    row = None
    if baseline_id is not None:
        row = (
            conn.execute(
                select(requirement_baselines).where(
                    requirement_baselines.c.id == baseline_id,
                    requirement_baselines.c.project_id == project_id,
                )
            )
            .mappings()
            .first()
        )
    if row is None:
        raise ApiError(404, "BASELINE_NOT_FOUND", "Not found", "No such approved baseline in this project")
    return dict(row)


@router.post(
    BASE + "/runs",
    response_model=Run,
    status_code=202,
    summary="Queue a generation run: generate, expand, regenerate, suggest_missing or (MIGRATION) match. "
    "It only suggests. Contributors",
    responses={s: PROBLEM for s in (403, 404, 409, 422)},
)
def create_run(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    payload: Annotated[RunCreate, Body()],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    def handler(conn: Connection) -> tuple[int, dict[str, Any]]:
        access = authorize(conn, principal, request, EDIT, project_id, lock="no_key")
        _writable(access.project)
        ensure_editable(conn, project_id)
        tree = ensure_tree(conn, principal, access.project)
        p = payload
        if p.action in ("generate", "suggest_missing"):
            baseline = _baseline(conn, project_id, p.baseline_id)
            visible, _ = baseline_requirements(conn, access.project, baseline["id"])
            if not visible:
                raise conflict(
                    "NOTHING_TO_BREAK_DOWN",
                    "No requirement of this baseline is visible to you: its sources are hidden",
                )
            steps = [{"key": "outline", "state": "todo"}]
        elif p.action == "match":  # INPROOM-315: MIGRATION projects only
            if access.project["mode"] != "MIGRATION":
                raise conflict(
                    "NOT_A_MIGRATION_PROJECT", "Only MIGRATION projects match against existing Jira issues"
                )
            n = breakdown_nodes.c
            stmt = select(n.id, n.kind, n.match).where(
                n.tree_id == tree["id"], n.kind.in_(("epic", "story")), n.removed_at.is_(None)
            )
            if p.node_id is not None:
                node = load_node(conn, project_id, p.node_id)
                if node["kind"] == "subtask":
                    raise unprocessable("CANNOT_MATCH", "Subtasks follow their Story; match the Story")
                stmt = stmt.where(n.id == p.node_id)
            from app.breakdown.match import needs_match

            todo = [r for r in conn.execute(stmt).mappings() if p.node_id or needs_match(r["match"])]
            if not todo:
                raise conflict(
                    "NOTHING_TO_MATCH", "Every Epic and Story is matched; ask for one node to match it again"
                )
            steps = [{"key": "match:0", "state": "todo"}]
        else:
            if p.node_id is None:
                raise unprocessable("NODE_REQUIRED", f"{p.action} needs node_id")
            node = load_node(conn, project_id, p.node_id)
            if p.action == "expand" and node["kind"] == "subtask":
                raise unprocessable("CANNOT_EXPAND", "A Subtask has no children; regenerate it instead")
            if p.baseline_id is not None:
                _baseline(conn, project_id, p.baseline_id)
            steps = [{"key": f"detail:n:{node['id']}", "state": "todo"}]
        r = breakdown_runs.c
        active = conn.execute(
            select(r.id).where(r.tree_id == tree["id"], r.status.in_(("queued", "running")))
        ).scalar()
        if active:
            raise conflict("RUN_IN_PROGRESS", f"Run {active} is still in progress; wait for it to finish")
        run_id = uuid.uuid4()
        conn.execute(
            insert(breakdown_runs).values(
                id=run_id,
                tenant_id=principal.tenant_id,
                project_id=project_id,
                tree_id=tree["id"],
                action=p.action,
                node_id=p.node_id,
                baseline_id=p.baseline_id,
                options={"include_children": p.include_children, "include_subtasks": p.include_subtasks},
                steps=steps,
                progress={"done": 0, "total": len(steps)},
                requested_by=principal.user_id,
                requester_roles=sorted(principal.roles),
            )
        )
        queue.enqueue(conn, principal.tenant_id, project_id, "breakdown", run_id, "manual")
        _record(
            conn,
            principal,
            request,
            "breakdown.run.queued",
            project_id,
            "breakdown_run",
            run_id,
            {
                "action": p.action,
                "node_id": str(p.node_id) if p.node_id else None,
                "baseline_id": str(p.baseline_id) if p.baseline_id else None,
            },
        )
        row = conn.execute(select(breakdown_runs).where(r.id == run_id)).mappings().one()
        return 202, _run_body(dict(row))

    fingerprint = request_fingerprint(
        "POST", (BASE + "/runs").format(project_id=project_id), payload.model_dump(mode="json")
    )
    return run_idempotent(principal.tenant_id, idempotency_key, fingerprint, handler)


@router.get(
    BASE + "/runs/{run_id}",
    response_model=Run,
    summary="A generation run: status, progress, error and model calls",
    responses={403: PROBLEM, 404: PROBLEM},
)
def get_run(request: Request, principal: CurrentPrincipal, project_id: uuid.UUID, run_id: uuid.UUID):
    with tenant_session(principal.tenant_id) as conn:
        authorize(conn, principal, request, "project.read", project_id)
        row = (
            conn.execute(
                select(breakdown_runs).where(
                    breakdown_runs.c.id == run_id, breakdown_runs.c.project_id == project_id
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise ApiError(404, "BREAKDOWN_RUN_NOT_FOUND", "Not found", "No such breakdown run here")
        return _run_body(dict(row))


# ---------------------------------------------------------------- decisions


def _load_suggestion(conn: Connection, project_id: uuid.UUID, suggestion_id: uuid.UUID) -> dict[str, Any]:
    s, r = breakdown_suggestions.c, breakdown_runs.c
    row = (
        conn.execute(
            select(breakdown_suggestions)
            .join(breakdown_runs, r.id == s.run_id)
            .where(s.id == suggestion_id, r.project_id == project_id)
            .with_for_update(of=breakdown_suggestions)
        )
        .mappings()
        .first()
    )
    if row is None:
        raise ApiError(404, "SUGGESTION_NOT_FOUND", "Not found", "No such suggestion here")
    return dict(row)


def _settle(conn: Connection, principal: Principal, row: dict[str, Any], state: str, **payload: Any) -> None:
    conn.execute(
        update(breakdown_suggestions)
        .where(breakdown_suggestions.c.id == row["id"])
        .values(
            state=state,
            decided_by=principal.user_id,
            decided_at=func.now(),
            version=row["version"] + 1,
            payload=row["payload"] | payload,
        )
    )


def _children(conn: Connection, row: dict[str, Any]) -> list[dict[str, Any]]:
    s = breakdown_suggestions.c
    return [
        dict(c)
        for c in conn.execute(
            select(breakdown_suggestions)
            .where(s.parent_suggestion_id == row["id"], s.state == "pending")
            .order_by(s.position, s.id)
            .with_for_update()
        ).mappings()
    ]


def _unique_ref(conn: Connection, tree_id: uuid.UUID, parent_ref: str | None, kind: str, basis: str) -> str:
    ref, k = write_plan.make_ref(parent_ref, kind, basis), 1
    # a removed node keeps its ref: what replaces it is another item, with its own Jira issue (INPROOM-344)
    while conn.execute(
        select(breakdown_nodes.c.id).where(breakdown_nodes.c.tree_id == tree_id, breakdown_nodes.c.ref == ref)
    ).first():
        k += 1
        ref = write_plan.make_ref(parent_ref, kind, f"{basis}#{k}")
    return ref


def accept_child(
    conn, principal: Principal, project: dict, target, row: dict, with_children: bool
) -> list[str]:
    """Create the proposed node (origin ai) under its parent; returns the ids of every node created."""
    p = row["payload"]
    parent_id = row["node_id"]
    if row["parent_suggestion_id"]:
        parent_sug = (
            conn.execute(
                select(breakdown_suggestions).where(breakdown_suggestions.c.id == row["parent_suggestion_id"])
            )
            .mappings()
            .one()
        )
        if parent_sug["state"] != "accepted":
            raise conflict("PARENT_NOT_ACCEPTED", "Accept the proposed parent first")
        parent_id = uuid.UUID(parent_sug["payload"]["node_id"])
    parent = check_parent(conn, project["id"], row["tree_id"], p["kind"], parent_id)
    n = breakdown_nodes.c
    position = conn.execute(
        select(func.coalesce(func.max(n.position) + 1, 0)).where(
            n.tree_id == row["tree_id"], n.parent_id == parent_id if parent_id else n.parent_id.is_(None)
        )
    ).scalar_one()
    node_id = uuid.uuid4()
    conn.execute(
        insert(breakdown_nodes).values(
            id=node_id,
            tenant_id=principal.tenant_id,
            project_id=project["id"],
            tree_id=row["tree_id"],
            parent_id=parent_id,
            kind=p["kind"],
            ref=_unique_ref(conn, row["tree_id"], parent["ref"] if parent else None, p["kind"], p["basis"]),
            position=position,
            origin="ai",
            title=p["title"],
            fields=p["fields"],
            field_origins=dict.fromkeys(p["fields"], "ai"),
            source_refs=p["source_refs"],
            model=p["model"],
            match=row["match"],  # INPROOM-315: what matching found; a person decides on the node
            validation=validate(p["kind"], p["fields"], target),
            created_by=principal.user_id,
            updated_by=principal.user_id,
        )
    )
    write_revision(conn, principal, load_node(conn, project["id"], node_id), "ai_accept")
    _settle(conn, principal, row, "accepted", node_id=str(node_id))
    created = [str(node_id)]
    if with_children:
        for child in _children(conn, row):
            created += accept_child(conn, principal, project, target, child, True)
    return created


def reject_child(conn, principal: Principal, row: dict) -> int:
    _settle(conn, principal, row, "rejected")
    return 1 + sum(reject_child(conn, principal, c) for c in _children(conn, row))


def accept_patch(
    conn, principal: Principal, project: dict, target, row: dict, chosen: list[str] | None
) -> list[str]:
    p = row["payload"]
    node = load_node(conn, project["id"], row["node_id"], lock=True)
    if node["version"] != row["based_on_version"]:  # shown as stale on every read; nothing is changed
        raise conflict(
            "SUGGESTION_STALE",
            "The node changed after this was suggested; regenerate it to compare with the current version",
        )
    default = [k for k in p["after"] if k not in p.get("human_fields", [])]
    fields_ = default if chosen is None else chosen
    unknown = sorted(set(fields_) - set(p["after"]))
    if unknown:
        raise unprocessable("UNKNOWN_FIELD", f"Not part of this suggestion: {', '.join(unknown)}")
    if not fields_:
        raise unprocessable("NOTHING_TO_CHANGE", "Choose at least one field, or reject the suggestion")
    values = {**(node["fields"] or {}), **{k: p["after"][k] for k in fields_}}
    origins = {**(node["field_origins"] or {}), **dict.fromkeys(fields_, "ai")}
    refs = {
        (str(r["baseline_id"]), r["requirement_n"]): r
        for r in [*node["source_refs"], *p.get("source_refs", [])]
    }
    conn.execute(
        update(breakdown_nodes)
        .where(breakdown_nodes.c.id == node["id"])
        .values(
            fields=values,
            field_origins=origins,
            source_refs=list(refs.values()),
            model=p.get("model"),
            validation=validate(node["kind"], values, target),
            revision=node["revision"] + 1,
            version=node["version"] + 1,
            updated_by=principal.user_id,
            updated_at=func.now(),
        )
    )
    write_revision(conn, principal, load_node(conn, project["id"], node["id"]), "ai_accept")
    _settle(conn, principal, row, "accepted", accepted_fields=sorted(fields_))
    return sorted(fields_)


@router.post(
    BASE + "/suggestions/{suggestion_id}/decision",
    response_model=Suggestion,
    summary="Accept or reject a suggestion: a proposed child (with its descendants) or chosen fields of a "
    "patch (If-Match: the suggestion version). Contributors",
    responses={s: PROBLEM for s in (403, 404, 409, 412, 422, 428)},
)
def decide(
    request: Request,
    response: Response,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    suggestion_id: uuid.UUID,
    payload: Annotated[Decision, Body()],
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
):
    expected = parse_if_match(if_match, "suggestion")
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, EDIT, project_id, lock="no_key")
        _writable(access.project)
        ensure_editable(conn, project_id)
        row = _load_suggestion(conn, project_id, suggestion_id)
        if row["version"] != expected:
            raise precondition_failed(
                f"The suggestion was decided meanwhile; it is at version {row['version']}"
            )
        if row["state"] != "pending":
            raise conflict("SUGGESTION_SETTLED", f"This suggestion is already {row['state']}")
        if payload.action == "accept":  # INPROOM-319: what is accepted is exactly what was reviewed, complete
            status = conn.execute(
                select(breakdown_runs.c.status).where(breakdown_runs.c.id == row["run_id"])
            ).scalar()
            if status in ("queued", "running"):
                raise conflict(
                    "RUN_NOT_FINISHED",
                    "The run that proposed this is still working on it; accept it when the run has finished",
                )
        seen = Seen(conn, access.project)
        if payload.action == "accept" and seen.why_not(row["payload"].get("source_refs") or []):
            raise conflict("SOURCE_HIDDEN", "It was written from a source you may no longer see")
        tree = load_tree(conn, project_id)
        target = target_of(conn, access.project, tree["jira_source_id"] if tree else None)
        if row["kind"] == "child":
            outcome: dict[str, Any] = (
                {
                    "created": accept_child(
                        conn, principal, access.project, target, row, payload.include_children
                    )
                }
                if payload.action == "accept"
                else {"rejected": reject_child(conn, principal, row)}
            )
        elif payload.action == "accept":
            outcome = {"fields": accept_patch(conn, principal, access.project, target, row, payload.fields)}
        else:
            _settle(conn, principal, row, "rejected")
            outcome = {"rejected": 1}
        _record(
            conn,
            principal,
            request,
            "breakdown.suggestion.decided",
            project_id,
            "breakdown_suggestion",
            suggestion_id,
            {"action": payload.action, "kind": row["kind"], "run_id": str(row["run_id"])} | outcome,
        )
        done = (
            conn.execute(select(breakdown_suggestions).where(breakdown_suggestions.c.id == suggestion_id))
            .mappings()
            .one()
        )
        nodes = {
            n["id"]: dict(n)
            for n in conn.execute(
                select(breakdown_nodes).where(breakdown_nodes.c.tree_id == row["tree_id"])
            ).mappings()
        }
        body = suggestion_body(dict(done), nodes, seen)
    response.headers["ETag"] = f'"{body["version"]}"'
    return body
