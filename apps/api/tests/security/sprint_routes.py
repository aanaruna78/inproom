"""Shared by the role matrix and the tenant-isolation suite: the sprint board routes (INPROOM-352) and a
world's sprint (an active sprint of its Jira source, with one issue)."""

import uuid

ROUTES = {
    ("GET", "/v1/projects/{project_id}/sprints"): "project.read",
    ("GET", "/v1/projects/{project_id}/sprints/{sprint_id}"): "project.read",
    ("GET", "/v1/projects/{project_id}/sprints/{sprint_id}/issues"): "project.read",
}


def seed_sprint(tenant: uuid.UUID, project_id: str, source_id: str) -> str:
    """What a Jira sync would have stored: a sprint and one issue in it."""
    from sqlalchemy import insert

    from app.db import tenant_session
    from app.db_schema import jira_issue_facts, jira_sprints

    scope = {"tenant_id": tenant, "project_id": uuid.UUID(project_id), "source_id": uuid.UUID(source_id)}
    with tenant_session(tenant) as conn:
        sprint = conn.execute(
            insert(jira_sprints)
            .values(
                **scope,
                sprint_id="12",
                board_id="1",
                board_name="ABC board",
                name="Sprint 12",
                state="active",
            )
            .returning(jira_sprints.c.id)
        ).scalar_one()
        conn.execute(
            insert(jira_issue_facts).values(
                **scope,
                issue_id="20002",
                key="ABC-2",
                status="In Progress",
                category="in_progress",
                sprint_ids=["12"],
            )
        )
    return str(sprint)
