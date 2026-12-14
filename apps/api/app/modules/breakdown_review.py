"""Breakdown review: submitting the exact Jira changes for approval (INPROOM-323 / story INPROOM-48, agreed
2026-12-14).

A review is a `breakdown-review` process instance (a reserved built-in: processes/breakdown-review@1.yaml).
Submitting builds the write plan's Jira payloads (app/breakdown/payload.py) and submits them as the next
INPROOM-43 proposal version to the instance's `review` stage: SHA-256 of the canonical content, with the
source revisions the cited requirements come from pinned, so a changed or hidden source makes an approval
stale. The same content again is the same version. While a version awaits a decision the tree is locked
(409 TREE_IN_REVIEW). Nothing here writes to Jira: publishing is INPROOM-49.
"""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, Request
from pydantic import BaseModel
from sqlalchemy import Connection, func, insert, select, update

from app.api_errors import ApiError, conflict
from app.auth import CurrentPrincipal
from app.authz import authorize
from app.breakdown import payload as payloads
from app.db_schema import (
    breakdown_reviews,
    breakdown_runs,
    requirement_baselines,
    source_objects,
)
from app.idempotency import request_fingerprint, run_idempotent
from app.modules.breakdown import BASE, EDIT, PROBLEM, _record, _writable, plan_now
from app.processes import proposals, runtime

router = APIRouter(tags=["breakdown"])
PROCESS = "breakdown-review"
OPEN = ("in_review", "changes_requested")


class ReviewItem(BaseModel):
    ref: str
    node_id: uuid.UUID
    kind: str
    action: Literal["create", "update", "reuse"]
    title: str
    key: str | None = None
    issue_type: str | None = None
    fields: dict[str, Any] | None = None
    changes: list[str] = []


class Review(BaseModel):
    id: uuid.UUID
    tree_id: uuid.UUID
    instance_id: uuid.UUID
    status: Literal["in_review", "changes_requested", "approved", "rejected"]
    submission: int  # 1, 2, ... one per submitted content
    proposal_entry: (
        int  # the INPROOM-43 proposal it is: version `proposal_version` of stage entry `proposal_entry`
    )
    proposal_version: int
    proposal_sha256: str
    submitted_by: str
    counts: dict[str, int]
    items: list[ReviewItem]
    version: int
    created_at: datetime
    updated_at: datetime


def open_review(conn: Connection, tree_id: Any, *, lock: bool = False) -> dict[str, Any] | None:
    r = breakdown_reviews.c
    stmt = select(breakdown_reviews).where(r.tree_id == tree_id, r.status.in_(OPEN))
    row = conn.execute(stmt.with_for_update() if lock else stmt).mappings().first()
    return dict(row) if row else None


def baselines_of(conn: Connection, project_id: Any, nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ids = sorted({r["baseline_id"] for n in nodes for r in n.get("source_refs") or []})
    if not ids:
        return []
    b = requirement_baselines.c
    rows = conn.execute(
        select(b.id, b.draft_id, b.revision, b.requirements).where(
            b.project_id == project_id, b.id.in_([uuid.UUID(i) for i in ids])
        )
    ).mappings()
    return [dict(r) for r in rows]


def sources_of(
    conn: Connection, project_id: Any, nodes: list[dict[str, Any]], baselines: list[dict[str, Any]]
) -> list[uuid.UUID]:
    """The uploaded documents the cited requirements come from: pinned at their current revision, so a change
    or a hidden source makes an approval stale (INPROOM-43)."""
    cited = {(r["baseline_id"], r["requirement_n"]) for n in nodes for r in n.get("source_refs") or []}
    documents = {
        a["document_id"]
        for b in baselines
        for req in b["requirements"]
        if (str(b["id"]), req["n"]) in cited
        for a in req.get("anchors") or []
        if a.get("kind") == "section"
    }
    if not documents:
        return []
    o = source_objects.c
    return sorted(
        conn.execute(
            select(o.id).where(
                o.project_id == project_id,
                o.source_kind == "upload",
                o.source_id == project_id,
                o.external_id.in_(sorted(documents)),
            )
        ).scalars(),
        key=str,
    )[: proposals.MAX_SOURCES]


def review_body(conn: Connection, review: dict[str, Any]) -> dict[str, Any]:
    from app.db_schema import process_proposals

    instance = runtime.load(conn, review["project_id"], review["instance_id"])
    pp = process_proposals.c
    p = (
        conn.execute(
            select(process_proposals).where(
                pp.instance_id == instance["id"],
                pp.entry == review["proposal_entry"],
                pp.version == review["proposal_version"],
            )
        )
        .mappings()
        .one()
    )
    body = p["body"]
    return Review(
        **{
            k: review[k]
            for k in (
                "id",
                "tree_id",
                "instance_id",
                "status",
                "submission",
                "proposal_entry",
                "proposal_version",
            )
        },
        version=review["version"],
        proposal_sha256=p["sha256"],
        submitted_by=review["submitted_by"],
        counts=body["counts"],
        items=body["items"],
        created_at=review["created_at"],
        updated_at=review["updated_at"],
    ).model_dump(mode="json")


@router.post(
    BASE + "/reviews",
    status_code=201,
    response_model=Review,
    summary="Submit the breakdown for approval as the exact Jira changes it would cause (contributors). The "
    "same content again answers 200 with the same version. Never writes to Jira",
    responses={200: {"model": Review}} | {s: PROBLEM for s in (403, 404, 409, 422)},
)
def submit_review(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    def handler(conn: Connection) -> tuple[int, dict[str, Any]]:
        access = authorize(conn, principal, request, EDIT, project_id, lock="no_key")
        _writable(access.project)
        now = plan_now(conn, access.project)
        tree, plan, nodes = now["tree"], now["plan"], now["nodes"]
        if tree is None or not nodes:
            raise conflict("EMPTY_TREE", "The tree has no Epics, Stories or Subtasks to submit")
        if conn.execute(
            select(breakdown_runs.c.id).where(
                breakdown_runs.c.tree_id == tree["id"], breakdown_runs.c.status.in_(("queued", "running"))
            )
        ).first():
            raise conflict("RUN_IN_PROGRESS", "A breakdown run is still working: submit when it has finished")
        if not plan["ready"]:
            blockers = plan["blockers"] + [
                b | {"ref": i["ref"], "title": i["title"]} for i in plan["items"] for b in i["blockers"]
            ]
            raise ApiError(
                409,
                "PLAN_BLOCKED",
                "Conflict",
                f"The write plan is blocked ({len(blockers)} blockers): fix them, then submit",
                blockers=blockers[:100],
            )
        built = payloads.build(nodes, now["target"])
        baselines = baselines_of(conn, project_id, nodes)
        body = {
            "tree_id": str(tree["id"]),
            "baselines": sorted(
                (
                    {"id": str(b["id"]), "draft_id": str(b["draft_id"]), "revision": b["revision"]}
                    for b in baselines
                ),
                key=lambda b: b["id"],
            ),
            "items": built["items"],
            "counts": built["counts"],
        }
        c = built["counts"]
        summary = f"Breakdown: {c['create']} to create, {c['update']} to update, {c['reuse']} to reuse"
        actor = runtime.Actor(principal, access.member_roles, getattr(request.state, "trace_id", None))
        review = open_review(conn, tree["id"], lock=True)
        if review is None:
            instance = runtime.start_reserved(conn, actor, access.project, PROCESS, "Breakdown review")
        else:
            instance = runtime.load(conn, project_id, review["instance_id"], lock=True)
        if instance["stage"] == "prepare":  # a first submission, or after changes were requested
            instance = runtime.end_stage(conn, actor, instance, "done", instance["entry"])
        p, created = proposals.submit(
            conn,
            actor,
            instance,
            summary=summary,
            body=body,
            target={"source_id": str(now["target"]["source_id"])},
            source_ids=sources_of(conn, project_id, nodes, baselines),
            expected_entry=instance["entry"],
        )
        r = breakdown_reviews.c
        if review is None:
            review_id = conn.execute(
                insert(breakdown_reviews)
                .values(
                    tenant_id=principal.tenant_id,
                    project_id=project_id,
                    tree_id=tree["id"],
                    instance_id=instance["id"],
                    status="in_review",
                    proposal_entry=p["entry"],
                    proposal_version=p["version"],
                    submitted_by=principal.user_id,
                )
                .returning(r.id)
            ).scalar_one()
        else:
            review_id = review["id"]
            if created or review["status"] != "in_review":
                conn.execute(
                    update(breakdown_reviews)
                    .where(r.id == review_id)
                    .values(
                        status="in_review",
                        submission=r.submission + (1 if created else 0),
                        proposal_entry=p["entry"],
                        proposal_version=p["version"],
                        submitted_by=principal.user_id,
                        version=r.version + 1,
                        updated_at=func.now(),
                    )
                )
        if created:
            _record(
                conn,
                principal,
                request,
                "breakdown.review.submitted",
                project_id,
                "breakdown_review",
                review_id,
                {"proposal_version": p["version"], "sha256": p["sha256"], "counts": c},
            )
        row = dict(conn.execute(select(breakdown_reviews).where(r.id == review_id)).mappings().one())
        return (201 if created else 200), review_body(conn, row)

    fingerprint = request_fingerprint("POST", (BASE + "/reviews").format(project_id=project_id), [])
    return run_idempotent(principal.tenant_id, idempotency_key, fingerprint, handler)
