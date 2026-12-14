"""Shared by the role matrix and the tenant-isolation suite: request bodies and preconditions for the
breakdown routes (INPROOM-313), and a world's tree (an Epic, a Story and a Subtask)."""

ROUTES = {
    ("GET", "/v1/projects/{project_id}/breakdown"): "project.read",
    ("PUT", "/v1/projects/{project_id}/breakdown/target"): "project.requirements.edit",
    ("POST", "/v1/projects/{project_id}/breakdown/nodes"): "project.requirements.edit",
    ("PATCH", "/v1/projects/{project_id}/breakdown/nodes/{node_id}"): "project.requirements.edit",
    ("GET", "/v1/projects/{project_id}/breakdown/nodes/{node_id}/revisions"): "project.read",
    ("GET", "/v1/projects/{project_id}/breakdown/plan"): "project.read",
}
CREATED = {("POST", "/v1/projects/{project_id}/breakdown/nodes")}


def breakdown_body(method: str, path: str, jira_source_id: str) -> dict | None:
    if "/breakdown" not in path:
        return None
    if method == "POST" and path.endswith("/nodes"):
        return {"json": {"kind": "epic", "title": "Matrix epic"}}
    if method == "PATCH":
        return {"json": {"title": "World epic"}}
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
