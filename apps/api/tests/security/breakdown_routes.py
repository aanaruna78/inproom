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
REVIEW_READS = {  # INPROOM-324
    ("GET", "/v1/projects/{project_id}/breakdown/reviews"): "project.read",
    ("GET", "/v1/projects/{project_id}/breakdown/reviews/{review_id}"): "project.read",
}
ROUTES |= REVIEW_READS
DECISION = ("POST", "/v1/projects/{project_id}/breakdown/reviews/{review_id}/decision")  # INPROOM-325
ROUTES[DECISION] = "project.requirements.approve"
PUBLISH = ("POST", "/v1/projects/{project_id}/breakdown/publish")  # INPROOM-331
ROUTES[PUBLISH] = "project.requirements.approve"
SETTLE = ("POST", "/v1/projects/{project_id}/breakdown/publish/{publish_run_id}/items/{item_ref}/settle")
ROUTES[SETTLE] = "project.settings.update"  # INPROOM-332: project admins
ROUTES |= {
    ("GET", "/v1/projects/{project_id}/breakdown/publish"): "project.read",
    ("GET", "/v1/projects/{project_id}/breakdown/publish/{publish_run_id}"): "project.read",
}
LINK_DECISIONS = ("POST", "/v1/projects/{project_id}/breakdown/nodes/{node_id}/link/decisions")  # INPROOM-340
UNLINK = ("POST", "/v1/projects/{project_id}/breakdown/nodes/{node_id}/link/unlink")
ROUTES[LINK_DECISIONS] = ROUTES[UNLINK] = "project.requirements.edit"
ROUTES[("GET", "/v1/projects/{project_id}/breakdown/trace")] = "project.read"  # INPROOM-341
REMOVE = ("POST", "/v1/projects/{project_id}/breakdown/nodes/{node_id}/remove")  # INPROOM-344
ROUTES[REMOVE] = "project.requirements.edit"
TRACE_CHECK = ("POST", "/v1/projects/{project_id}/breakdown/trace/check")
ROUTES[TRACE_CHECK] = "project.requirements.edit"
MOVE = ("POST", "/v1/projects/{project_id}/breakdown/nodes/{node_id}/move")  # INPROOM-345
COPY = ("POST", "/v1/projects/{project_id}/breakdown/nodes/{node_id}/copy")
ROUTES[MOVE] = ROUTES[COPY] = "project.requirements.edit"
CREATED.add(COPY)
RESTORE = ("POST", "/v1/projects/{project_id}/breakdown/nodes/{node_id}/restore")  # INPROOM-346
BATCH = ("POST", "/v1/projects/{project_id}/breakdown/batch")
ROUTES[RESTORE] = ROUTES[BATCH] = "project.requirements.edit"
ROUTES[("GET", "/v1/projects/{project_id}/breakdown/nodes")] = "project.read"  # INPROOM-347
ROUTES[("GET", "/v1/projects/{project_id}/breakdown/nodes/{node_id}")] = "project.read"  # INPROOM-348
# The shared worlds' projects are NEW projects: authorized callers get 409 NOT_A_MIGRATION_PROJECT. Their Jira
# write mode is read-only, so a submission's plan is blocked (409 PLAN_BLOCKED) and the tree is never locked.
# The world's review is closed, so an authorized decision is 409 REVIEW_SETTLED, and publishing is refused by
# its preflight (409 PUBLISH_PREFLIGHT_FAILED: nothing approved). The world's publish run has no items: 404.
BUSINESS_RULE = {MATCH: "409", REVIEWS: "409", DECISION: "409", PUBLISH: "409", SETTLE: "404"}
BUSINESS_RULE |= {LINK_DECISIONS: "404", UNLINK: "404"}  # the world's nodes are not in Jira
BUSINESS_RULE[REMOVE] = "409"  # the world's Epic has a Story below it, which the body does not name
BUSINESS_RULE[MOVE] = "422"  # the body names no sibling to go in front of (INVALID_POSITION)
BUSINESS_RULE[RESTORE] = "409"  # the world's Epic is in the tree (NOT_REMOVED)
ACCEPTED = {("POST", "/v1/projects/{project_id}/breakdown/runs"), TRACE_CHECK}


def breakdown_body(method: str, path: str, jira_source_id: str) -> dict | None:
    if "/breakdown" not in path:
        return None
    if path.endswith("/link/decisions"):
        return {"json": {"choice": "keep", "fields": {"summary": "0" * 64}}}
    if path.endswith("/remove"):
        return {"json": {"below": [], "reason": "matrix"}}
    if path.endswith("/move"):
        return {"json": {"before": "00000000-0000-0000-0000-000000000009"}}
    if path.endswith("/copy"):
        return {"json": {}}  # the world's Epic, alone, last at the top
    if path.endswith("/restore"):
        return {}
    if path.endswith("/batch"):  # the caller names the world's Epic and its version
        node = "00000000-0000-0000-0000-000000000009"
        return {
            "json": {"operations": [{"op": "edit", "node_id": node, "version": 1, "title": "World epic"}]}
        }
    if path.endswith("/link/unlink"):
        return {"json": {"reason": "matrix"}}
    if method == "POST" and path.endswith("/nodes"):
        return {"json": {"kind": "epic", "title": "Matrix epic"}}
    if method == "PATCH":
        return {"json": {"title": "World epic"}}
    if method == "POST" and path.endswith("/runs"):
        return {"json": {"action": "regenerate", "node_id": None}}  # the caller fills the node
    if method == "POST" and path.endswith("/reviews/{review_id}/decision"):
        sha = "0" * 64
        return {
            "json": {
                "decision": "reject",
                "submission": 1,
                "proposal_version": 1,
                "proposal_sha256": sha,
                "note": "matrix",
            }
        }
    if method == "POST" and path.endswith("/decision"):
        return {"json": {"action": "reject"}}
    if method == "POST" and path.endswith("/settle"):
        return {"json": {"outcome": "not_sent", "reason": "matrix"}}
    if method == "POST" and path.endswith("/publish"):
        review = "00000000-0000-0000-0000-000000000001"
        return {"json": {"review_id": review, "submission": 1, "proposal_sha256": "0" * 64}}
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


def seed_review(tenant, project_id: str) -> str:
    """A closed (rejected) breakdown review of the world's tree with one empty submission, for the review
    reads (INPROOM-324). A world's plan is blocked, so it is seeded through the runtime; closed, so the tree
    stays editable. Returns the review's id."""
    import uuid

    from sqlalchemy import insert, select

    from app.auth import Principal
    from app.db import tenant_session
    from app.db_schema import breakdown_reviews, breakdown_trees, projects
    from app.processes import proposals, runtime

    pid = uuid.UUID(project_id)
    with tenant_session(tenant) as conn:
        project = dict(conn.execute(select(projects).where(projects.c.id == pid)).mappings().one())
        tree = conn.execute(
            select(breakdown_trees.c.id).where(breakdown_trees.c.project_id == pid)
        ).scalar_one()
        actor = runtime.Actor(
            Principal(user_id="owner", tenant_id=tenant, roles=frozenset({"tenant_admin"})),
            frozenset({"product_owner"}),
        )
        row = runtime.start_reserved(conn, actor, project, "breakdown-review", "World review")
        row = runtime.end_stage(conn, actor, row, "done", row["entry"])
        counts = {"create": 0, "update": 0, "reuse": 0, "fields_changed": 0}
        p, _ = proposals.submit(
            conn,
            actor,
            row,
            summary="World review",
            body={"tree_id": str(tree), "baselines": [], "items": [], "counts": counts},
            target=None,
            source_ids=[],
            expected_entry=row["entry"],
        )
        return str(
            conn.execute(
                insert(breakdown_reviews)
                .values(
                    tenant_id=tenant,
                    project_id=pid,
                    tree_id=tree,
                    instance_id=row["id"],
                    status="rejected",
                    proposal_entry=p["entry"],
                    proposal_version=p["version"],
                    submitted_by="owner",
                )
                .returning(breakdown_reviews.c.id)
            ).scalar_one()
        )


def seed_publish(tenant, project_id: str, review_id: str) -> str:
    """A finished publish run of the world's (closed) review with no items, for the publish reads
    (INPROOM-331). Returns its id."""
    import uuid

    from sqlalchemy import insert, select

    from app.db import tenant_session
    from app.db_schema import breakdown_publish_runs, breakdown_reviews

    with tenant_session(tenant) as conn:
        review = (
            conn.execute(select(breakdown_reviews).where(breakdown_reviews.c.id == uuid.UUID(review_id)))
            .mappings()
            .one()
        )
        return str(
            conn.execute(
                insert(breakdown_publish_runs)
                .values(
                    tenant_id=tenant,
                    project_id=uuid.UUID(project_id),
                    review_id=review["id"],
                    instance_id=review["instance_id"],
                    proposal_entry=review["proposal_entry"],
                    proposal_version=review["proposal_version"],
                    proposal_sha256="0" * 64,
                    status="finished",
                    created_by="owner",
                )
                .returning(breakdown_publish_runs.c.id)
            ).scalar_one()
        )
