"""INPROOM-85 / story INPROOM-18 AC 4: no cross-tenant read, write or existence leak through any route or
at the database layer.

Every API route must be classified in ROUTES. Adding an endpoint without classifying it fails
`test_every_route_is_classified`, so new endpoints cannot skip isolation testing.
"""

import base64
import json
import uuid
from dataclasses import dataclass, replace

import pytest
from fastapi.routing import APIRoute
from sqlalchemy import text

from app.db import tenant_session
from app.db_schema import TENANT_SCOPED_TABLES
from app.main import create_app
from tests.auth_helpers import bearer
from tests.fakes import confluence as fc
from tests.fakes import jira as fj
from tests.fakes.github import VALID_TOKEN
from tests.model_key_helpers import KEY_BODY, seed_key
from tests.security import breakdown_routes, process_routes, readiness_routes, sprint_routes
from tests.security.conftest import record
from tests.security.requirement_routes import requirements_body

pytestmark = pytest.mark.integration

# kind: public | self | tenant_collection | workspace_scoped | project_scoped
ROUTES: dict[tuple[str, str], str] = {
    ("GET", "/healthz"): "public",
    ("GET", "/readyz"): "public",
    ("GET", "/v1/me"): "self",
    ("POST", "/v1/workspaces"): "tenant_collection",
    ("GET", "/v1/workspaces"): "tenant_collection",
    ("POST", "/v1/workspaces/{workspace_id}/projects"): "workspace_scoped",
    ("GET", "/v1/workspaces/{workspace_id}/projects"): "workspace_scoped",
    ("GET", "/v1/projects/{project_id}"): "project_scoped",
    ("PATCH", "/v1/projects/{project_id}"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/archive"): "project_scoped",
    # INPROOM-94: membership, effective permissions, tenant user directory
    ("GET", "/v1/users"): "tenant_collection",
    ("GET", "/v1/projects/{project_id}/members"): "project_scoped",
    ("PUT", "/v1/projects/{project_id}/members/{user_id}"): "project_scoped",
    ("DELETE", "/v1/projects/{project_id}/members/{user_id}"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/permissions/me"): "project_scoped",
    # INPROOM-102: versioned settings
    ("GET", "/v1/projects/{project_id}/settings"): "project_scoped",
    ("PUT", "/v1/projects/{project_id}/settings"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/settings/versions"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/settings/versions/{version}"): "project_scoped",
    # INPROOM-103: lifecycle
    ("POST", "/v1/projects/{project_id}/lifecycle"): "project_scoped",
    # INPROOM-109: Git connections (tenant-level) and project source selection
    ("POST", "/v1/connections"): "tenant_collection",
    ("GET", "/v1/connections"): "tenant_collection",
    ("GET", "/v1/connections/{connection_id}"): "connection_scoped",
    ("POST", "/v1/connections/{connection_id}/check"): "connection_scoped",
    ("PUT", "/v1/connections/{connection_id}/credential"): "connection_scoped",
    ("POST", "/v1/connections/{connection_id}/revoke"): "connection_scoped",
    ("GET", "/v1/connections/{connection_id}/repositories"): "connection_scoped",
    ("GET", "/v1/projects/{project_id}/sources/repositories"): "project_scoped",
    ("PUT", "/v1/projects/{project_id}/sources/repositories/{connection_id}/{repo_id}"): "project_scoped",
    ("DELETE", "/v1/projects/{project_id}/sources/repositories/{connection_id}/{repo_id}"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/sources/scope"): "project_scoped",
    # INPROOM-131: Jira sources
    ("GET", "/v1/connections/{connection_id}/jira/projects"): "connection_scoped",
    ("GET", "/v1/projects/{project_id}/sources/jira"): "project_scoped",
    ("PUT", "/v1/projects/{project_id}/sources/jira/{ref}"): "project_scoped",
    ("DELETE", "/v1/projects/{project_id}/sources/jira/{ref}"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/sources/jira/{source_id}/discover"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/sources/jira/{source_id}/schema"): "project_scoped",
    ("PUT", "/v1/projects/{project_id}/sources/jira/{source_id}/mapping"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/sources/jira/{source_id}/issues"): "project_scoped",
    # INPROOM-135: Confluence sources
    ("GET", "/v1/connections/{connection_id}/confluence/spaces"): "connection_scoped",
    ("GET", "/v1/projects/{project_id}/sources/confluence"): "project_scoped",
    ("PUT", "/v1/projects/{project_id}/sources/confluence/{ref}"): "project_scoped",
    ("DELETE", "/v1/projects/{project_id}/sources/confluence/{ref}"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/sources/confluence/{source_id}/sync"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/sources/confluence/{source_id}/pages"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/sources/confluence/{source_id}/pages/{page_id}"): "project_scoped",
    (
        "GET",
        "/v1/projects/{project_id}/sources/confluence/{source_id}/pages/{page_id}/content",
    ): "project_scoped",
    # INPROOM-110: unauthenticated, HMAC-signed webhook receiver (covered by test_webhooks_integration.py)
    ("POST", "/v1/hooks/github/{tenant_id}/{connection_id}"): "webhook",
    ("POST", "/v1/hooks/jira/{tenant_id}/{connection_id}"): "webhook",
    ("POST", "/v1/hooks/confluence/{tenant_id}/{connection_id}"): "webhook",
    # INPROOM-143
    ("POST", "/v1/connections/{connection_id}/webhook-secret"): "connection_scoped",
    # INPROOM-144
    ("GET", "/v1/projects/{project_id}/sources/sync-status"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/sources/jobs"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/sources/{kind}/{source_id}/reconcile"): "project_scoped",
    # INPROOM-151
    ("GET", "/v1/projects/{project_id}/migration"): "project_scoped",
    ("PUT", "/v1/projects/{project_id}/migration"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/migration/scan"): "project_scoped",
    # INPROOM-152
    ("GET", "/v1/projects/{project_id}/migration/issues"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/migration/confirm"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/migration/drift"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/content"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/code/search"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/provenance/resolve"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/knowledge/changes"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/knowledge/status"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/knowledge/search"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/knowledge/retrieve"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/knowledge/index"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/graph/nodes"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/graph/nodes/{key}"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/graph/edges"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/graph/status"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/graph/trace"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/graph/edges"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/graph/edges/{edge_id}/review"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/models/tasks/{task}"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/models"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/models/calls"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/memory/snapshots"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/memory/snapshots"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/memory/snapshots/{version}"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/memory/snapshots/{version}/diff"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/memory/snapshots/{version}/verify"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/knowledge/index/failures"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/knowledge/reindex"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/knowledge/refresh"): "project_scoped",
    ("PUT", "/v1/projects/{project_id}/sources/jira/{source_id}/security"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/sources/{kind}/{source_id}/policy"): "project_scoped",
    ("PUT", "/v1/projects/{project_id}/sources/{kind}/{source_id}/policy"): "project_scoped",
    (
        "GET",
        "/v1/projects/{project_id}/content/{kind}/{source_id}/{external_id}/revisions/{seq}/provenance",
    ): ("project_scoped"),
    ("GET", "/v1/projects/{project_id}/code/snapshots"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/code/files"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/content/parse-failures"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/content/{kind}/{source_id}/{external_id}/revisions/{seq}/document"): (
        "project_scoped"
    ),
    ("POST", "/v1/projects/{project_id}/documents"): "project_scoped",
    ("PUT", "/v1/projects/{project_id}/documents/{document_id}"): "project_scoped",
    ("DELETE", "/v1/projects/{project_id}/documents/{document_id}"): "project_scoped",
    # INPROOM-305: requirement drafts
    ("POST", "/v1/projects/{project_id}/requirements"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/requirements"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/requirements/{draft_id}"): "project_scoped",
    ("PATCH", "/v1/projects/{project_id}/requirements/{draft_id}"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/requirements/{draft_id}/documents"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/requirements/{draft_id}/documents/link"): "project_scoped",
    ("PUT", "/v1/projects/{project_id}/requirements/{draft_id}/documents/{document_id}"): "project_scoped",
    ("DELETE", "/v1/projects/{project_id}/requirements/{draft_id}/documents/{document_id}"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/requirements/{draft_id}/revisions"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/requirements/{draft_id}/revisions/{n}"): "project_scoped",
    # INPROOM-306: analyses, review, notes and baselines
    ("POST", "/v1/projects/{project_id}/requirements/{draft_id}/analyses"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/requirements/{draft_id}/analyses"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/requirements/{draft_id}/analyses/{analysis_id}"): "project_scoped",
    (
        "PATCH",
        "/v1/projects/{project_id}/requirements/{draft_id}/analyses/{analysis_id}/items/{item_id}",
    ): "project_scoped",
    (
        "POST",
        "/v1/projects/{project_id}/requirements/{draft_id}/analyses/{analysis_id}/items",
    ): "project_scoped",
    (
        "PATCH",
        "/v1/projects/{project_id}/requirements/{draft_id}/analyses/{analysis_id}/findings/{finding_id}",
    ): "project_scoped",
    ("POST", "/v1/projects/{project_id}/requirements/{draft_id}/notes"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/requirements/{draft_id}/notes"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/requirements/{draft_id}/approve"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/requirements/{draft_id}/baselines"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/requirements/{draft_id}/baseline"): "project_scoped",
    **dict.fromkeys(breakdown_routes.ROUTES, "project_scoped"),  # INPROOM-313
    **dict.fromkeys(sprint_routes.ROUTES, "project_scoped"),  # INPROOM-352
    **dict.fromkeys(readiness_routes.ROUTES, "project_scoped"),  # INPROOM-355
    ("GET", "/v1/projects/{project_id}/content/{kind}/{source_id}/{external_id}"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/content/{kind}/{source_id}/{external_id}/revisions/{seq}/raw"): (
        "project_scoped"
    ),
    (
        "GET",
        "/v1/projects/{project_id}/content/{kind}/{source_id}/{external_id}/revisions/{seq}/derivatives",
    ): ("project_scoped"),
    ("POST", "/v1/projects/{project_id}/content/invalidate"): "project_scoped",
    # INPROOM-274: process definitions (built-ins are shared; tenant versions are the tenant's)
    ("GET", "/v1/process-definitions"): "tenant_collection",
    ("GET", "/v1/process-definitions/schema"): "tenant_collection",
    ("GET", "/v1/process-definitions/{key}/versions/{version}"): "tenant_collection",
    ("POST", "/v1/process-definitions/validate"): "tenant_collection",
    ("POST", "/v1/process-definitions"): "tenant_collection",
    ("GET", "/v1/projects/{project_id}/processes"): "project_scoped",  # INPROOM-275
    # INPROOM-281: process instances
    ("POST", "/v1/projects/{project_id}/process-instances"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/process-instances"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/process-instances/{instance_id}"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/evidence"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/events"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/votes"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/hold"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/resume"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/cancel"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/settle"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/process-instances/migrate"): "project_scoped",
    (
        "POST",
        "/v1/projects/{project_id}/process-instances/{instance_id}/proposals",
    ): "project_scoped",  # INPROOM-285
    ("GET", "/v1/projects/{project_id}/process-instances/{instance_id}/proposals"): "project_scoped",
    (
        "GET",
        "/v1/projects/{project_id}/process-instances/{instance_id}/proposals/{version}",
    ): "project_scoped",
    (
        "POST",
        "/v1/projects/{project_id}/process-instances/{instance_id}/tools/{tool}",
    ): "project_scoped",  # INPROOM-292
    ("GET", "/v1/projects/{project_id}/process-instances/{instance_id}/tools"): "project_scoped",
    # INPROOM-300
    ("GET", "/v1/projects/{project_id}/evidence"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/evidence/export"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/evidence/{chain}"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/audit-events"): "project_scoped",
    ("GET", "/v1/projects/{project_id}/audit-events/export"): "project_scoped",
    ("GET", "/v1/evidence/export"): "tenant_collection",
    ("GET", "/v1/audit-events"): "tenant_collection",
    ("GET", "/v1/audit-events/export"): "tenant_collection",
    ("GET", "/v1/tenant/audit-retention"): "tenant_collection",  # INPROOM-301
    ("PUT", "/v1/tenant/audit-retention"): "tenant_collection",
    # INPROOM-240: customer model keys
    ("POST", "/v1/model-keys"): "tenant_collection",
    ("GET", "/v1/model-keys"): "tenant_collection",
    ("GET", "/v1/model-keys/{key_id}"): "connection_scoped",
    ("PUT", "/v1/model-keys/{key_id}/secret"): "connection_scoped",
    ("POST", "/v1/model-keys/{key_id}/revoke"): "connection_scoped",
    ("PUT", "/v1/model-keys/{key_id}/grants/{project_id}"): "connection_scoped",
    ("DELETE", "/v1/model-keys/{key_id}/grants/{project_id}"): "connection_scoped",
    ("GET", "/v1/tenant/model-defaults"): "tenant_collection",  # INPROOM-250
    ("PUT", "/v1/tenant/model-defaults"): "tenant_collection",
    ("GET", "/v1/tenant/model-budget"): "tenant_collection",  # INPROOM-256
    ("PUT", "/v1/tenant/model-budget"): "tenant_collection",
    ("GET", "/v1/tenant/model-usage"): "tenant_collection",
    ("GET", "/v1/projects/{project_id}/models/usage"): "project_scoped",
    # INPROOM-146
    ("GET", "/v1/connections/attention"): "tenant_collection",
    ("GET", "/v1/connections/{connection_id}/sources"): "connection_scoped",
    ("GET", "/v1/connections/{connection_id}/impact"): "connection_scoped",
    ("POST", "/v1/connections/{connection_id}/adopt"): "connection_scoped",
    # INPROOM-145
    ("POST", "/v1/projects/{project_id}/sources/{kind}/{source_id}/exclude"): "project_scoped",
    ("POST", "/v1/projects/{project_id}/sources/{kind}/{source_id}/include"): "project_scoped",
}

SCOPED = [
    r for r, kind in ROUTES.items() if kind in ("workspace_scoped", "project_scoped", "connection_scoped")
]
AUTHENTICATED = [r for r, kind in ROUTES.items() if kind not in ("public", "webhook")]


def app_routes() -> set[tuple[str, str]]:
    found = set()
    for route in create_app().routes:
        if isinstance(route, APIRoute):
            for method in route.methods - {"HEAD", "OPTIONS"}:
                found.add((method, route.path_format))  # "{external_id:path}" -> "{external_id}"
    return found


def test_every_route_is_classified():
    unclassified = app_routes() - ROUTES.keys()
    stale = ROUTES.keys() - app_routes()
    assert not unclassified, f"Classify these routes in ROUTES and cover them: {sorted(unclassified)}"
    assert not stale, f"ROUTES lists routes that no longer exist: {sorted(stale)}"


@dataclass
class Tenant:
    id: uuid.UUID
    headers: dict
    workspace: dict
    project: dict
    connection: dict
    jira: dict
    jira_source: dict
    confluence: dict
    confluence_source: dict
    document: dict
    model_key: str = ""
    instance: str = ""  # INPROOM-281

    def secrets(self) -> list[str]:
        """Identifiers and names that must never appear in another tenant's responses."""
        return [
            str(self.id),
            self.workspace["id"],
            self.workspace["slug"],
            self.workspace["name"],
            self.project["id"],
            self.project["key"],
            self.project["name"],
            self.connection["id"],
            self.connection["display_name"],
            self.jira["id"],
            self.jira["display_name"],
            self.jira_source["id"],
            self.confluence["id"],
            self.confluence["display_name"],
            self.confluence_source["id"],
            self.document["document_id"],
        ]


# Building the two tenants costs ~1 s. The per-route probe (every call is a denied cross-tenant attempt,
# which changes nothing) shares one pair per session; the other tests build their own. Tokens are re-minted
# per test.
_SHARED: dict[str, tuple["Tenant", "Tenant"]] = {}


@pytest.fixture
def world(request, db_client, tokens, fake_github, fake_jira, fake_confluence):
    if request.node.originalname != "test_cross_tenant_access_is_masked_audited_and_leak_free":
        return _build_world(db_client, tokens)
    if "probe" not in _SHARED:
        _SHARED["probe"] = _build_world(db_client, tokens)
    return tuple(
        replace(
            t, headers=bearer(tokens.mint(tenant_id=t.id, user_id=f"admin-{label}", roles=["tenant_admin"]))
        )
        for t, label in zip(_SHARED["probe"], ("a", "b"), strict=True)
    )


def _build_world(db_client, tokens) -> tuple["Tenant", "Tenant"]:
    def make(label: str) -> Tenant:
        tid = uuid.uuid4()
        h = bearer(tokens.mint(tenant_id=tid, user_id=f"admin-{label}", roles=["tenant_admin"]))
        suffix = uuid.uuid4().hex[:6]
        ws = db_client.post(
            "/v1/workspaces",
            json={"slug": f"{label}-{suffix}", "name": f"Secret workspace {label}{suffix}"},
            headers=h,
        ).json()
        key = f"{label.upper()}{suffix[:4].upper()}"
        pj = db_client.post(
            f"/v1/workspaces/{ws['id']}/projects",
            json={"key": key, "name": f"Secret project {label}{suffix}", "mode": "NEW"},
            headers=h,
        ).json()
        conn = db_client.post(
            "/v1/connections",
            json={"display_name": f"Secret GitHub {label}{suffix}", "token": VALID_TOKEN},
            headers=h,
        ).json()
        selected = db_client.put(
            f"/v1/projects/{pj['id']}/sources/repositories/{conn['id']}/1",
            json={"branches": ["main"]},
            headers=h,
        )
        assert selected.status_code == 200, selected.text
        jira = db_client.post(
            "/v1/connections",
            json={
                "provider": "jira",
                "display_name": f"Secret Jira {label}{suffix}",
                "base_url": "https://acme.atlassian.net",
                "email": fj.EMAIL,
                "token": fj.VALID_TOKEN,
            },
            headers=h,
        ).json()
        source = db_client.put(f"/v1/projects/{pj['id']}/sources/jira/{jira['id']}:ABC", headers=h)
        assert source.status_code == 200, source.text
        confluence = db_client.post(
            "/v1/connections",
            json={
                "provider": "confluence",
                "display_name": f"Secret Confluence {label}{suffix}",
                "base_url": "https://acme.atlassian.net",
                "email": fc.EMAIL,
                "token": fc.VALID_TOKEN,
            },
            headers=h,
        ).json()
        space = db_client.put(
            f"/v1/projects/{pj['id']}/sources/confluence/{confluence['id']}:ENG",
            json={"required_labels": ["approved"]},
            headers=h,
        )
        assert space.status_code == 200, space.text
        doc = db_client.post(
            f"/v1/projects/{pj['id']}/documents",
            files={"file": (f"secret-{label}.md", b"# Secret")},
            headers=h,
        )
        assert doc.status_code == 201, doc.text
        from app.content import graph  # INPROOM-217: the document's graph node, for the graph routes

        graph.run(tid, uuid.UUID(pj["id"]))
        return Tenant(
            tid,
            h,
            ws,
            pj,
            conn,
            jira,
            source.json(),
            confluence,
            space.json()["source"],
            doc.json(),
            str(seed_key(tid)),
            process_routes.start(db_client, pj["id"], h),
        )

    return make("a"), make("b")


def _pick(path: str, t: Tenant) -> dict:
    """The connection a route acts on (Jira and Confluence routes need their own provider's connection)."""
    if "/jira" in path:
        return t.jira
    if "/confluence" in path or path.endswith(("/webhook-secret", "/adopt")):
        return t.confluence
    return t.connection


def _request(client, method, path_template, tenant_ids: Tenant, headers):
    path = path_template.format(
        workspace_id=tenant_ids.workspace["id"],
        project_id=tenant_ids.project["id"],
        user_id=tenant_ids.project.get("owner_id", "someone"),  # a real member of the victim project
        version=1,
        connection_id=_pick(path_template, tenant_ids)["id"],
        repo_id="1",
        ref=(
            f"{tenant_ids.confluence['id']}:ENG"
            if "/confluence" in path_template
            else f"{tenant_ids.jira['id']}:ABC"
        ),
        source_id=(
            tenant_ids.confluence_source
            if ("/confluence" in path_template or "{kind}" in path_template)
            else tenant_ids.jira_source
        )["id"],
        page_id="101",
        kind="confluence",
        external_id="101",
        seq=1,
        document_id=tenant_ids.document["document_id"],
        key=f"doc:{tenant_ids.document['document_id']}",
        edge_id=1,
        task="knowledge.answer@1",
        tool="knowledge.retrieve",
        key_id=tenant_ids.model_key,
        instance_id=tenant_ids.instance,
        chain="write:00000000-0000-0000-0000-000000000000:jira.write",
        draft_id=tenant_ids.project["id"],  # any id: the project check comes first
        n=1,
        analysis_id=tenant_ids.project["id"],
        item_id=tenant_ids.project["id"],
        finding_id=tenant_ids.project["id"],
        node_id=tenant_ids.project["id"],  # any id: the project check comes first
        run_id=tenant_ids.project["id"],
        issue_id="20002",  # the victim's story: the project check comes first
        suggestion_id=tenant_ids.project["id"],
        review_id=tenant_ids.project["id"],
        publish_run_id=tenant_ids.project["id"],
        sprint_id=tenant_ids.project["id"],
        item_ref="E-matrix",
    )
    if path_template.endswith("/export"):  # INPROOM-300: an export needs a bounded range
        path += "?from=2026-01-01T00:00:00Z&to=2026-02-01T00:00:00Z"
    if (
        path_template.endswith(("/repositories", "/jira/projects", "/confluence/spaces"))
        and "{connection_id}" in path_template
    ):
        path += f"?project_id={tenant_ids.project['id']}"
    if path_template.endswith("/graph/trace"):
        path += f"?key=doc:{tenant_ids.document['document_id']}"
    if path_template.endswith("/code/search"):
        path += "?q=handler"
    if path_template.endswith("/memory/snapshots/{version}/diff"):
        path += "?against=1"
    if path_template.endswith("/code/files"):
        path += "?repository=acme/api&branch=main&path=src/app.py"
    kwargs: dict = {"headers": dict(headers)}
    if (body := process_routes.instance_body(method, path_template)) is not None:
        kwargs["json"] = body
        kwargs["headers"]["Idempotency-Key"] = uuid.uuid4().hex
    elif (body := requirements_body(method, path_template)) is not None:
        kwargs.update(body)
        if method in ("PATCH", "PUT") or path_template.endswith("/approve"):
            kwargs["headers"]["If-Match"] = '"1"'
    elif (body := readiness_routes.body(method, path_template, tenant_ids.project["id"])) is not None:
        kwargs.update(body)
    elif (
        body := breakdown_routes.breakdown_body(method, path_template, tenant_ids.jira_source["id"])
    ) is not None:
        kwargs.update(body)
        if method in ("PUT", "PATCH") or path_template.endswith(
            ("/decision", "/match", "/link/decisions", "/link/unlink", "/remove", "/move", "/restore")
        ):
            kwargs["headers"]["If-Match"] = '"1"'
    elif path_template == "/v1/connections" and method == "POST":
        kwargs["json"] = {"display_name": f"x-{uuid.uuid4().hex[:6]}", "token": VALID_TOKEN}
    elif method == "PUT" and path_template == "/v1/tenant/model-defaults":
        kwargs["json"] = {"policy": "cloud_allowed"}
        kwargs["headers"]["If-Match"] = '"0"'
    elif method == "PUT" and path_template == "/v1/tenant/model-budget":
        kwargs["json"] = {"monthly_tokens": 1000}
        kwargs["headers"]["If-Match"] = '"0"'
    elif method == "PUT" and path_template == "/v1/tenant/audit-retention":
        kwargs["json"] = {"retention_years": 7}
    elif path_template == "/v1/model-keys" and method == "POST":
        kwargs["json"] = KEY_BODY | {"name": f"x-{uuid.uuid4().hex[:6]}"}
        kwargs["headers"]["Idempotency-Key"] = uuid.uuid4().hex
    elif method == "PUT" and path_template.endswith("/secret"):
        kwargs["json"] = {"key": KEY_BODY["key"]}
        kwargs["headers"]["If-Match"] = '"1"'
    elif method == "PUT" and "/grants/" in path_template:
        kwargs["json"] = {"models": ["main"]}
    elif method == "PUT" and path_template.endswith("/credential"):
        kwargs["json"] = {"token": VALID_TOKEN}
    elif method == "PUT" and "/sources/repositories/" in path_template:
        kwargs["json"] = {"branches": ["main"]}
    elif method == "PUT" and "/members/" in path_template:
        kwargs["json"] = {"roles": ["viewer"]}
    elif method == "POST" and path_template.endswith("/adopt"):
        kwargs["json"] = {"from_connection_id": tenant_ids.connection["id"]}
    elif method == "PUT" and path_template.endswith("/policy"):
        kwargs["json"] = {"tier": "untrusted", "classification": "public", "reason": "cross-tenant"}
        kwargs["headers"]["If-Match"] = '"0"'
    elif method == "POST" and path_template.endswith("/provenance/resolve"):
        kwargs["json"] = {
            "citations": [
                {
                    "kind": "confluence",
                    "source_id": tenant_ids.confluence_source["id"],
                    "external_id": "101",
                    "seq": 1,
                }
            ]
        }
    elif method == "POST" and path_template.endswith("/documents"):
        kwargs["files"] = {"file": ("x.md", b"# cross-tenant")}
    elif method == "PUT" and "/documents/" in path_template:
        kwargs["files"] = {"file": ("x.md", b"# cross-tenant")}
        kwargs["headers"]["If-Match"] = '"1"'
    elif method == "POST" and path_template.endswith("/content/invalidate"):
        kwargs["json"] = {
            "kind": "confluence",
            "source_id": tenant_ids.confluence_source["id"],
            "reason": "cross-tenant",
        }
    elif method == "POST" and path_template.endswith("/migration/confirm"):
        kwargs["headers"]["If-Match"] = '"1"'
    elif method == "PUT" and path_template.endswith("/migration"):
        kwargs["json"] = {"jira_source_id": tenant_ids.jira_source["id"]}
    elif method == "POST" and path_template.endswith("/knowledge/reindex"):
        kwargs["json"] = {"scope": "chunks", "reason": "cross-tenant"}
    elif method == "POST" and path_template.endswith(("/knowledge/search", "/knowledge/retrieve")):
        kwargs["json"] = {"query": "secret"}
    elif method == "POST" and path_template.endswith("/graph/edges"):
        doc = f"doc:{tenant_ids.document['document_id']}"
        kwargs["json"] = {"from_key": doc, "kind": "x_link", "to_key": "doc:other", "reason": "cross-tenant"}
    elif method == "POST" and path_template.endswith("/review"):
        kwargs["json"] = {"action": "reject", "reason": "cross-tenant"}
    elif method == "POST" and path_template.endswith("/tasks/{task}"):
        kwargs["json"] = {"question": "secret"}
        kwargs["headers"]["Idempotency-Key"] = uuid.uuid4().hex
    elif method == "POST" and path_template.endswith("/memory/snapshots"):
        kwargs["json"] = {"reason": "cross-tenant"}
    elif method == "POST" and path_template.endswith("/knowledge/refresh"):
        kwargs["json"] = {"reason": "cross-tenant"}
    elif method == "PUT" and path_template.endswith("/security"):
        kwargs["json"] = {"include_secured": True, "allowed_levels": [], "reason": "cross-tenant"}
        kwargs["headers"]["If-Match"] = '"1"'
    elif method == "PUT" and path_template.endswith("/mapping"):
        kwargs["json"] = {"fields": {}}
        kwargs["headers"]["If-Match"] = '"1"'
    elif method == "PUT" and path_template.endswith("/settings"):
        kwargs["json"] = {"settings": {"write_mode": "draft_only"}}
        kwargs["headers"]["If-Match"] = '"1"'
    elif method == "POST" and path_template.endswith("/lifecycle"):
        kwargs["json"] = {"action": "archive"}
    elif method == "POST" and path_template.endswith("/projects"):
        kwargs["json"] = {"key": "XTENANT", "name": "Cross tenant write", "mode": "NEW"}
    elif method == "PATCH":
        kwargs["json"] = {"name": "Cross tenant rename"}
        kwargs["headers"]["If-Match"] = f'"{tenant_ids.project["version"]}"'
    return client.request(method, path, **kwargs)


def _ghost(tenant_id: uuid.UUID) -> Tenant:
    """Random ids that exist nowhere (for existence probes and auth checks)."""
    return Tenant(
        tenant_id,
        {},
        {"id": str(uuid.uuid4()), "slug": "ghost-ws", "name": "Ghost workspace"},
        {"id": str(uuid.uuid4()), "version": 1, "key": "GHOST", "name": "Ghost project"},
        {"id": str(uuid.uuid4()), "display_name": "Ghost connection"},
        {"id": str(uuid.uuid4()), "display_name": "Ghost Jira"},
        {"id": str(uuid.uuid4())},
        {"id": str(uuid.uuid4()), "display_name": "Ghost Confluence"},
        {"id": str(uuid.uuid4())},
        {"document_id": str(uuid.uuid4())},
        str(uuid.uuid4()),
        str(uuid.uuid4()),
    )


def _assert_no_leak(response, victim: Tenant):
    blob = response.text + json.dumps(dict(response.headers))
    leaked = [s for s in victim.secrets() if s in blob]
    assert not leaked, f"response leaked {leaked}"


def test_cross_tenant_attempts_do_not_modify_victim_data(db_client, world, owner_engine):
    a, b = world
    for method, path in SCOPED:
        _request(db_client, method, path, a, b.headers)
    after = db_client.get(f"/v1/projects/{a.project['id']}", headers=a.headers).json()
    assert (after["name"], after["status"], after["version"]) == (a.project["name"], "ACTIVE", 1)
    with owner_engine.connect() as conn:
        a_projects = conn.execute(
            text("SELECT count(*) FROM projects WHERE tenant_id=:t"), {"t": a.id}
        ).scalar()
        b_projects = conn.execute(
            text("SELECT count(*) FROM projects WHERE tenant_id=:t"), {"t": b.id}
        ).scalar()
    assert (a_projects, b_projects) == (1, 1)
    record("all workspace/project routes", "victim data after attacks", "unchanged", "unchanged")


def test_collections_never_contain_other_tenants_items(db_client, world):
    a, b = world
    for viewer, victim in ((a, b), (b, a)):
        r = db_client.get("/v1/workspaces?limit=100", headers=viewer.headers)
        ids = {w["id"] for w in r.json()["items"]}
        assert viewer.workspace["id"] in ids and victim.workspace["id"] not in ids
        _assert_no_leak(r, victim)
        own = db_client.get(f"/v1/workspaces/{viewer.workspace['id']}/projects", headers=viewer.headers)
        _assert_no_leak(own, victim)
    record("GET /v1/workspaces", "list as other tenant", "own items only", "own items only")
    record(
        "GET /v1/workspaces/{workspace_id}/projects", "list own workspace", "own items only", "own items only"
    )


def test_uniqueness_does_not_leak_across_tenants(db_client, world):
    """Tenant B can reuse tenant A's slug and key; a 409 would reveal that A uses them."""
    a, b = world
    ws = db_client.post(
        "/v1/workspaces", json={"slug": a.workspace["slug"], "name": "Mine"}, headers=b.headers
    )
    pj = db_client.post(
        f"/v1/workspaces/{b.workspace['id']}/projects",
        json={"key": a.project["key"], "name": "Mine too"},
        headers=b.headers,
    )
    record("POST /v1/workspaces", "reuse tenant A's slug", "201", str(ws.status_code))
    record("POST /v1/workspaces/{workspace_id}/projects", "reuse tenant A's key", "201", str(pj.status_code))
    assert ws.status_code == 201 and pj.status_code == 201


def test_me_reports_only_the_callers_tenant(db_client, world):
    a, b = world
    r = db_client.get("/v1/me", headers=b.headers)
    record(
        "GET /v1/me",
        "tenant B token",
        "tenant B",
        "tenant B" if r.json()["tenant_id"] == str(b.id) else "other",
    )
    assert r.json()["tenant_id"] == str(b.id)
    _assert_no_leak(r, a)


def _forge_tid(token: str, tenant_id: uuid.UUID) -> str:
    header, payload, signature = token.split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    claims["tid"] = str(tenant_id)
    forged = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"{header}.{forged}.{signature}"


@pytest.mark.parametrize(("method", "path"), AUTHENTICATED, ids=[f"{m} {p}" for m, p in AUTHENTICATED])
def test_forged_or_missing_token_is_rejected_on_every_authenticated_route(db_client, tokens, method, path):
    """No seeded data needed: authentication fails before any lookup, so random ids are enough."""
    victim = _ghost(uuid.uuid4())
    attacker_token = tokens.mint(tenant_id=uuid.uuid4(), user_id="admin-b", roles=["tenant_admin"])
    forged = _forge_tid(attacker_token, victim.id)
    r = _request(db_client, method, path, victim, {"Authorization": f"Bearer {forged}"})
    record(f"{method} {path}", "token with tid forged to another tenant", "401", str(r.status_code))
    assert r.status_code == 401 and r.json()["code"] == "TOKEN_INVALID_SIGNATURE"
    _assert_no_leak(r, victim)
    r = _request(db_client, method, path, victim, {})
    record(f"{method} {path}", "no token", "401", str(r.status_code))
    assert r.status_code == 401
    _assert_no_leak(r, victim)


def test_public_routes_expose_no_tenant_data(db_client, world):
    a, b = world
    for method, path in (r for r, kind in ROUTES.items() if kind == "public"):
        r = db_client.request(method, path)
        _assert_no_leak(r, a)
        _assert_no_leak(r, b)
        record(f"{method} {path}", "unauthenticated read", "no tenant data", "no tenant data")


def test_database_hides_victim_rows_from_attacker_session(world, owner_engine):
    a, b = world
    with tenant_session(b.id) as conn:
        for table in TENANT_SCOPED_TABLES:
            column = "id" if table == "tenants" else "tenant_id"
            visible = conn.execute(
                text(f"SELECT count(*) FROM {table} WHERE {column} = :a"), {"a": a.id}
            ).scalar()
            record(f"DB {table}", "tenant B session selects tenant A rows", "0 rows", f"{visible} rows")
            assert visible == 0, table
    # Sanity: the rows really exist (seen by the owner, who bypasses RLS).
    with owner_engine.connect() as conn:
        assert (
            conn.execute(text("SELECT count(*) FROM projects WHERE tenant_id=:a"), {"a": a.id}).scalar() == 1
        )


@pytest.mark.parametrize(("method", "path"), SCOPED, ids=[f"{m} {p}" for m, p in SCOPED])
def test_cross_tenant_access_is_masked_audited_and_leak_free(db_client, world, owner_engine, method, path):
    """Per scoped route, tenant B using tenant A's ids gets:
    - a 404 that leaks nothing about tenant A (INPROOM-85);
    - exactly the response a random, non-existent id gets, so existence cannot be probed;
    - one DENIED audit row in B's own tenant naming only what B sent; A's trail untouched (INPROOM-90)."""
    a, b = world
    if "{key_id}" in path:
        target = a.model_key
    elif "{project_id}" in path:
        target = a.project["id"]
    elif "{connection_id}" in path:
        target = _pick(path, a)["id"]
    else:
        target = a.workspace["id"]
    with owner_engine.connect() as conn:
        victim_before = conn.execute(
            text("SELECT count(*) FROM audit_events WHERE tenant_id=:a"), {"a": a.id}
        ).scalar()
    foreign = _request(db_client, method, path, a, b.headers)
    with owner_engine.connect() as conn:
        rows = (
            conn.execute(
                text(
                    "SELECT * FROM audit_events WHERE tenant_id=:b AND target_id=:t AND outcome='DENIED' "
                    "AND trace_id=:trace"  # this request only: the shared world holds earlier probes too
                ),
                {"b": b.id, "t": target, "trace": foreign.headers["X-Trace-Id"]},
            )
            .mappings()
            .all()
        )
        victim_after = conn.execute(
            text("SELECT count(*) FROM audit_events WHERE tenant_id=:a"), {"a": a.id}
        ).scalar()
    missing = _request(db_client, method, path, _ghost(a.id), b.headers)

    def strip(resp):
        return resp.status_code, {k: v for k, v in resp.json().items() if k != "trace_id"}

    route = f"{method} {path}"
    record(route, "tenant B token + tenant A ids", "404", str(foreign.status_code))
    record(
        route,
        "existence probe (foreign vs random id)",
        "identical",
        "identical" if strip(foreign) == strip(missing) else "differs",
    )
    record(route, "foreign id probe audited (caller tenant)", "1 DENIED row", f"{len(rows)} DENIED row")
    assert foreign.status_code == 404 and foreign.json()["code"] == "NOT_FOUND", foreign.text
    _assert_no_leak(foreign, a)
    assert strip(foreign) == strip(missing)
    assert len(rows) == 1
    row = rows[0]
    assert row["actor_id"] == "admin-b" and row["reason"] == "resource not found or not accessible"
    assert row["trace_id"] == foreign.headers["X-Trace-Id"]
    assert row["project_id"] is None  # nothing about tenant A is recorded beyond the id the caller sent
    assert victim_after == victim_before


def test_missing_and_foreign_ids_are_audited_identically(db_client, world, owner_engine):
    a, b = world
    ghost = str(uuid.uuid4())
    foreign = db_client.get(f"/v1/projects/{a.project['id']}", headers=b.headers)
    missing = db_client.get(f"/v1/projects/{ghost}", headers=b.headers)
    with owner_engine.connect() as conn:
        rows = (
            conn.execute(
                text(
                    "SELECT target_id, action, outcome, reason FROM audit_events "
                    "WHERE tenant_id=:b AND target_id IN (:f, :g)"
                ),
                {"b": b.id, "f": a.project["id"], "g": ghost},
            )
            .mappings()
            .all()
        )
    shapes = {(r["action"], r["outcome"], r["reason"]) for r in rows}
    record(
        "GET /v1/projects/{project_id}",
        "audit shape foreign vs random id",
        "identical",
        "identical" if len(shapes) == 1 else "differs",
    )
    assert foreign.status_code == missing.status_code == 404
    assert len(rows) == 2 and len(shapes) == 1
