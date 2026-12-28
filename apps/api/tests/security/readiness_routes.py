"""Shared by the role matrix and the tenant-isolation suite: the readiness routes (INPROOM-355, INPROOM-357),
their request bodies, and a world's settled readiness run (of the world's sprint, with one story)."""

import uuid

RUNS = ("POST", "/v1/projects/{project_id}/readiness/runs")
OVERRIDE = ("PUT", "/v1/projects/{project_id}/readiness/stories/{issue_id}/override")
WITHDRAW = ("DELETE", "/v1/projects/{project_id}/readiness/stories/{issue_id}/override")
ROUTES = {
    RUNS: "project.requirements.edit",
    ("GET", "/v1/projects/{project_id}/readiness/runs"): "project.read",
    ("GET", "/v1/projects/{project_id}/readiness/runs/{run_id}"): "project.read",
    ("GET", "/v1/projects/{project_id}/readiness/runs/{run_id}/stories"): "project.read",
    ("GET", "/v1/projects/{project_id}/readiness/stories/{issue_id}"): "project.read",
    OVERRIDE: "project.requirements.approve",
    WITHDRAW: "project.requirements.approve",
}
STORY = "20002"  # the world's story, in its sprint and its run
# The world's story has no stored Jira record (no revision to bind): an authorized override is 409.
BUSINESS_RULE = {OVERRIDE: "409"}
ACCEPTED = {RUNS}  # a run queued


def is_readiness(path: str) -> bool:
    return "/readiness/" in path


def body(method: str, path: str, sprint_id: str) -> dict | None:
    if (method, path) == RUNS:
        return {"json": {"sprint_id": sprint_id}}
    if (method, path) == OVERRIDE:
        return {"json": {"reason": "Agreed in refinement", "revision_sha256": "0" * 64}}
    return None


def seed_run(tenant: uuid.UUID, project_id: str, source_id: str, sprint_id: str) -> str:
    """What a full sync and a finished run would have stored: the source's links built, and a run with one
    ready story."""
    from datetime import UTC, datetime

    from sqlalchemy import insert
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from app.db import tenant_session
    from app.db_schema import jira_sprint_reads, readiness_results, readiness_runs

    scope = {"tenant_id": tenant, "project_id": uuid.UUID(project_id), "source_id": uuid.UUID(source_id)}
    now = datetime.now(UTC)
    with tenant_session(tenant) as conn:
        stmt = pg_insert(jira_sprint_reads).values(**scope, read_at=now, facts_full_at=now, links_full_at=now)
        conn.execute(
            stmt.on_conflict_do_update(
                constraint="uq_jira_sprint_reads_source", set_={"links_full_at": now, "facts_full_at": now}
            )
        )
        run = conn.execute(
            insert(readiness_runs)
            .values(
                **scope,
                scope="sprint",
                sprint_id=uuid.UUID(sprint_id),
                status="succeeded",
                requested_by="owner",
                pinned=[],
                counts={"ready": 1},
                finished_at=now,
            )
            .returning(readiness_runs.c.id)
        ).scalar_one()
        conn.execute(
            insert(readiness_results).values(
                **scope, run_id=run, issue_id="20002", key="ABC-2", summary="World story", status="ready"
            )
        )
    return str(run)
