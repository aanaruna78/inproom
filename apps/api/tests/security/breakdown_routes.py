"""Shared by the role matrix and the tenant-isolation suite: request bodies and preconditions for the
breakdown routes (INPROOM-313), and a world's tree (an Epic, a Story and a Subtask)."""

ROUTES = {
    ("GET", "/v1/projects/{project_id}/breakdown"): "project.read",
    ("PUT", "/v1/projects/{project_id}/breakdown/target"): "project.requirements.edit",
    ("POST", "/v1/projects/{project_id}/breakdown/nodes"): "project.requirements.edit",
    ("PATCH", "/v1/projects/{project_id}/breakdown/nodes/{node_id}"): "project.requirements.edit",
    ("GET", "/v1/projects/{project_id}/breakdown/nodes/{node_id}/revisions"): "project.read",
    ("GET", "/v1/projects/{project_id}/breakdown/plan"): "project.read",
    # INPROOM-314: generation runs and decisions
    ("POST", "/v1/projects/{project_id}/breakdown/runs"): "project.requirements.edit",
    ("GET", "/v1/projects/{project_id}/breakdown/runs/{run_id}"): "project.read",
    ("POST", "/v1/projects/{project_id}/breakdown/suggestions/{suggestion_id}/decision"): (
        "project.requirements.edit"
    ),
}
CREATED = {("POST", "/v1/projects/{project_id}/breakdown/nodes")}
MATCH = ("POST", "/v1/projects/{project_id}/breakdown/nodes/{node_id}/match")  # INPROOM-315
ROUTES[MATCH] = "project.requirements.edit"
REVIEWS = ("POST", "/v1/projects/{project_id}/breakdown/reviews")  # INPROOM-323
ROUTES[REVIEWS] = "project.requirements.edit"
# The shared worlds' projects are NEW projects: authorized callers get 409 NOT_A_MIGRATION_PROJECT. Their Jira
# write mode is read-only, so a submission's plan is blocked (409 PLAN_BLOCKED) and the tree is never locked.
BUSINESS_RULE = {MATCH: "409", REVIEWS: "409"}
ACCEPTED = {("POST", "/v1/projects/{project_id}/breakdown/runs")}


def breakdown_body(method: str, path: str, jira_source_id: str) -> dict | None:
    if "/breakdown" not in path:
        return None
    if method == "POST" and path.endswith("/nodes"):
        return {"json": {"kind": "epic", "title": "Matrix epic"}}
    if method == "PATCH":
        return {"json": {"title": "World epic"}}
    if method == "POST" and path.endswith("/runs"):
        return {"json": {"action": "regenerate", "node_id": None}}  # the caller fills the node
    if method == "POST" and path.endswith("/decision"):
        return {"json": {"action": "reject"}}
    if method == "POST" and path.endswith("/match"):
        return {"json": {"decision": "create_anyway", "reason": "matrix"}}
    if method == "PUT":
        return {"json": {"jira_source_id": jira_source_id}}
    return {}


def seed_tree(client, project_id: str, owner: dict) -> str:
    """An Epic with a Story and a Subtask. Returns the Epic's id."""
    base = f"/v1/projects/{project_id}/breakdown/nodes"
    epic = client.post(base, json={"kind": "epic", "title": "World epic"}, headers=owner)
    assert epic.status_code == 201, epic.text
    story = client.post(
        base, json={"kind": "story", "title": "World story", "parent_id": epic.json()["id"]}, headers=owner
    )
    assert story.status_code == 201, story.text
    sub = client.post(
        base,
        json={"kind": "subtask", "title": "World subtask", "parent_id": story.json()["id"]},
        headers=owner,
    )
    assert sub.status_code == 201, sub.text
    return epic.json()["id"]


def current_versions(client, project_id: str, owner: dict) -> tuple[int, dict[str, int]]:
    """The tree's version and each node's, as they are now (a shared world moves on)."""
    tree = client.get(f"/v1/projects/{project_id}/breakdown", headers=owner).json()
    return tree["version"], {n["id"]: n["version"] for n in tree["nodes"]}


def seed_run(tenant, project_id: str) -> tuple[str, str]:
    """A finished regenerate run of the tree with one pending proposed Epic. Returns (run, suggestion)."""
    import uuid

    from sqlalchemy import insert, select

    from app.db import tenant_session
    from app.db_schema import breakdown_runs, breakdown_suggestions, breakdown_trees

    with tenant_session(tenant) as conn:
        tree = conn.execute(
            select(breakdown_trees.c.id).where(breakdown_trees.c.project_id == uuid.UUID(project_id))
        ).scalar_one()
        run = conn.execute(
            insert(breakdown_runs)
            .values(
                tenant_id=tenant,
                project_id=project_id,
                tree_id=tree,
                action="generate",
                status="succeeded",
                requested_by="owner",
            )
            .returning(breakdown_runs.c.id)
        ).scalar_one()
        payload = {
            "kind": "epic",
            "title": "Seeded",
            "fields": {},
            "source_refs": [],
            "model": None,
            "basis": "x",
        }
        suggestion = conn.execute(
            insert(breakdown_suggestions)
            .values(tenant_id=tenant, run_id=run, tree_id=tree, step="outline", kind="child", payload=payload)
            .returning(breakdown_suggestions.c.id)
        ).scalar_one()
    return str(run), str(suggestion)
