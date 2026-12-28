"""INPROOM-95 / story INPROOM-20 AC 1, 2, 3, 4, 8: every route x every role against the live API.

Expected outcomes are written independently of app.authz.policy: project permissions come from the agreed
matrix in tests/test_authz_policy.py (EXPECTED) and the visibility/tenant rules below. A wrong policy, a
skipped membership check or a route asking for the wrong permission all fail this suite.

Every API route must appear in ROUTE_RULES, or test_every_route_has_an_rbac_rule fails - a new endpoint
cannot ship without RBAC cases.
"""

import json
import os
import uuid
from dataclasses import dataclass, replace

import pytest
from sqlalchemy import text

from app.authz import policy
from tests.auth_helpers import bearer
from tests.fakes import confluence as fc
from tests.fakes import jira as fj
from tests.fakes.github import OTHER_TOKEN, VALID_TOKEN
from tests.model_key_helpers import KEY_BODY, seed_key
from tests.security import breakdown_routes, process_routes, readiness_routes, sprint_routes
from tests.security.conftest import record_rbac
from tests.security.requirement_routes import DRAFT_DOCUMENT, requirements_body, seed_analysis
from tests.security.test_tenant_isolation import app_routes
from tests.test_authz_policy import EXPECTED

# Agreed tenant-level rules (independent of policy.py).
TENANT_EXPECTED = {
    "tenant.read": {"*"},  # every signed-in user of the tenant
    "tenant.workspace.create": {"tenant_admin"},
    "workspace.project.create": {"tenant_admin"},
    "tenant.connection.manage": {"tenant_admin"},
    "tenant.model_key.manage": {"tenant_admin"},
    "tenant.model_policy.manage": {"tenant_admin"},
    "tenant.audit_retention.manage": {"tenant_admin"},  # INPROOM-301
    "tenant.process.manage": {"tenant_admin"},  # INPROOM-274
    "audit.read": {"tenant_admin", "auditor"},  # INPROOM-256: tenant-wide model usage
}
AUDITOR_CAP = {"project.read", "audit.read"}
# Agreed project rules for tenant roles without membership.
TENANT_ROLE_IN_PROJECT = {
    "tenant_admin": set(EXPECTED),  # acts as project_admin
    "auditor": {"project.read", "audit.read"},
}

pytestmark = pytest.mark.integration

# route -> (level, permission). level: public | self | tenant | workspace | project
ROUTE_RULES: dict[tuple[str, str], tuple[str, str | None]] = {
    ("GET", "/healthz"): ("public", None),
    ("GET", "/readyz"): ("public", None),
    ("GET", "/v1/me"): ("self", None),
    ("POST", "/v1/workspaces"): ("tenant", "tenant.workspace.create"),
    ("GET", "/v1/workspaces"): ("tenant", "tenant.read"),
    ("GET", "/v1/users"): ("tenant", "tenant.read"),
    ("POST", "/v1/workspaces/{workspace_id}/projects"): ("workspace", "workspace.project.create"),
    ("GET", "/v1/workspaces/{workspace_id}/projects"): ("workspace", "tenant.read"),
    ("GET", "/v1/projects/{project_id}"): ("project", "project.read"),
    ("PATCH", "/v1/projects/{project_id}"): ("project", "project.update"),
    ("POST", "/v1/projects/{project_id}/archive"): ("project", "project.archive"),
    ("GET", "/v1/projects/{project_id}/members"): ("project", "project.read"),
    ("PUT", "/v1/projects/{project_id}/members/{user_id}"): ("project", "project.member.manage"),
    ("DELETE", "/v1/projects/{project_id}/members/{user_id}"): ("project", "project.member.manage"),
    ("GET", "/v1/projects/{project_id}/permissions/me"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/settings"): ("project", "project.read"),
    ("PUT", "/v1/projects/{project_id}/settings"): ("project", "project.settings.update"),
    ("GET", "/v1/projects/{project_id}/settings/versions"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/settings/versions/{version}"): ("project", "project.read"),
    ("POST", "/v1/projects/{project_id}/lifecycle"): ("project", "project.archive"),
    # INPROOM-109
    ("POST", "/v1/connections"): ("tenant", "tenant.connection.manage"),
    ("GET", "/v1/connections"): ("tenant", "tenant.read"),
    ("GET", "/v1/connections/{connection_id}"): ("connection", "tenant.read"),
    ("POST", "/v1/connections/{connection_id}/check"): ("connection", "tenant.connection.manage"),
    ("PUT", "/v1/connections/{connection_id}/credential"): ("connection", "tenant.connection.manage"),
    ("POST", "/v1/connections/{connection_id}/revoke"): ("connection", "tenant.connection.manage"),
    ("GET", "/v1/connections/{connection_id}/repositories"): ("project", "project.source.manage"),
    ("GET", "/v1/projects/{project_id}/sources/repositories"): ("project", "project.read"),
    ("PUT", "/v1/projects/{project_id}/sources/repositories/{connection_id}/{repo_id}"): (
        "project",
        "project.source.manage",
    ),
    ("DELETE", "/v1/projects/{project_id}/sources/repositories/{connection_id}/{repo_id}"): (
        "project",
        "project.source.manage",
    ),
    ("GET", "/v1/projects/{project_id}/sources/scope"): ("project", "project.read"),
    # INPROOM-131: Jira sources
    ("GET", "/v1/connections/{connection_id}/jira/projects"): ("project", "project.source.manage"),
    ("GET", "/v1/projects/{project_id}/sources/jira"): ("project", "project.read"),
    ("PUT", "/v1/projects/{project_id}/sources/jira/{ref}"): ("project", "project.source.manage"),
    ("DELETE", "/v1/projects/{project_id}/sources/jira/{ref}"): ("project", "project.source.manage"),
    ("POST", "/v1/projects/{project_id}/sources/jira/{source_id}/discover"): (
        "project",
        "project.source.manage",
    ),
    ("GET", "/v1/projects/{project_id}/sources/jira/{source_id}/schema"): ("project", "project.read"),
    ("PUT", "/v1/projects/{project_id}/sources/jira/{source_id}/mapping"): (
        "project",
        "project.source.manage",
    ),
    ("GET", "/v1/projects/{project_id}/sources/jira/{source_id}/issues"): ("project", "project.read"),
    # INPROOM-135: Confluence sources
    ("GET", "/v1/connections/{connection_id}/confluence/spaces"): ("project", "project.source.manage"),
    ("GET", "/v1/projects/{project_id}/sources/confluence"): ("project", "project.read"),
    ("PUT", "/v1/projects/{project_id}/sources/confluence/{ref}"): ("project", "project.source.manage"),
    ("DELETE", "/v1/projects/{project_id}/sources/confluence/{ref}"): ("project", "project.source.manage"),
    ("POST", "/v1/projects/{project_id}/sources/confluence/{source_id}/sync"): (
        "project",
        "project.source.manage",
    ),
    ("GET", "/v1/projects/{project_id}/sources/confluence/{source_id}/pages"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/sources/confluence/{source_id}/pages/{page_id}"): (
        "project",
        "project.read",
    ),
    ("GET", "/v1/projects/{project_id}/sources/confluence/{source_id}/pages/{page_id}/content"): (
        "project",
        "project.read",
    ),
    # HMAC-signed, no user identity: tested in test_webhooks_integration.py
    ("POST", "/v1/hooks/github/{tenant_id}/{connection_id}"): ("webhook", None),
    ("POST", "/v1/hooks/jira/{tenant_id}/{connection_id}"): ("webhook", None),
    ("POST", "/v1/hooks/confluence/{tenant_id}/{connection_id}"): ("webhook", None),
    # INPROOM-143
    ("POST", "/v1/connections/{connection_id}/webhook-secret"): ("connection", "tenant.connection.manage"),
    # INPROOM-144
    ("GET", "/v1/projects/{project_id}/sources/sync-status"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/sources/jobs"): ("project", "project.read"),
    ("POST", "/v1/projects/{project_id}/sources/{kind}/{source_id}/reconcile"): (
        "project",
        "project.source.manage",
    ),
    # INPROOM-151
    ("GET", "/v1/projects/{project_id}/migration"): ("project", "project.read"),
    ("PUT", "/v1/projects/{project_id}/migration"): ("project", "project.source.manage"),
    ("POST", "/v1/projects/{project_id}/migration/scan"): ("project", "project.source.manage"),
    # INPROOM-152
    ("GET", "/v1/projects/{project_id}/migration/issues"): ("project", "project.read"),
    ("POST", "/v1/projects/{project_id}/migration/confirm"): ("project", "project.source.manage"),
    ("GET", "/v1/projects/{project_id}/migration/drift"): ("project", "project.read"),
    # INPROOM-158
    ("GET", "/v1/projects/{project_id}/content"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/content/{kind}/{source_id}/{external_id}"): (
        "project",
        "project.read",
    ),
    ("GET", "/v1/projects/{project_id}/content/{kind}/{source_id}/{external_id}/revisions/{seq}/raw"): (
        "project",
        "project.read",
    ),
    # INPROOM-159
    (
        "GET",
        "/v1/projects/{project_id}/content/{kind}/{source_id}/{external_id}/revisions/{seq}/derivatives",
    ): (
        "project",
        "project.read",
    ),
    ("POST", "/v1/projects/{project_id}/content/invalidate"): ("project", "project.source.manage"),
    # INPROOM-167
    ("GET", "/v1/projects/{project_id}/content/{kind}/{source_id}/{external_id}/revisions/{seq}/document"): (
        "project",
        "project.read",
    ),
    ("GET", "/v1/projects/{project_id}/content/parse-failures"): ("project", "project.read"),
    # INPROOM-183
    ("GET", "/v1/projects/{project_id}/sources/{kind}/{source_id}/policy"): ("project", "project.read"),
    ("PUT", "/v1/projects/{project_id}/sources/{kind}/{source_id}/policy"): (
        "project",
        "project.source.manage",
    ),
    # INPROOM-182
    ("POST", "/v1/projects/{project_id}/provenance/resolve"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/knowledge/changes"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/knowledge/status"): ("project", "project.read"),
    ("POST", "/v1/projects/{project_id}/knowledge/search"): ("project", "project.read"),
    ("POST", "/v1/projects/{project_id}/knowledge/retrieve"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/knowledge/index"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/graph/nodes"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/graph/nodes/{key}"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/graph/edges"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/graph/status"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/graph/trace"): ("project", "project.read"),
    ("POST", "/v1/projects/{project_id}/graph/edges"): ("project", "project.graph.curate"),
    ("POST", "/v1/projects/{project_id}/graph/edges/{edge_id}/review"): ("project", "project.graph.curate"),
    ("POST", "/v1/projects/{project_id}/models/tasks/{task}"): ("project", "artifact.propose"),
    ("GET", "/v1/projects/{project_id}/models"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/models/calls"): ("project", "audit.read"),
    ("POST", "/v1/projects/{project_id}/memory/snapshots"): ("project", "project.memory.publish"),
    ("GET", "/v1/projects/{project_id}/memory/snapshots"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/memory/snapshots/{version}"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/memory/snapshots/{version}/diff"): ("project", "project.read"),
    ("POST", "/v1/projects/{project_id}/memory/snapshots/{version}/verify"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/knowledge/index/failures"): ("project", "project.read"),
    ("POST", "/v1/projects/{project_id}/knowledge/reindex"): ("project", "project.source.manage"),
    ("POST", "/v1/projects/{project_id}/knowledge/refresh"): ("project", "project.source.manage"),
    ("PUT", "/v1/projects/{project_id}/sources/jira/{source_id}/security"): (
        "project",
        "project.source.manage",
    ),
    (
        "GET",
        "/v1/projects/{project_id}/content/{kind}/{source_id}/{external_id}/revisions/{seq}/provenance",
    ): (
        "project",
        "project.read",
    ),
    # INPROOM-175
    ("GET", "/v1/projects/{project_id}/code/search"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/code/snapshots"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/code/files"): ("project", "project.read"),
    # INPROOM-165
    ("POST", "/v1/projects/{project_id}/documents"): ("project", "project.content.upload"),
    ("PUT", "/v1/projects/{project_id}/documents/{document_id}"): ("project", "project.content.upload"),
    ("DELETE", "/v1/projects/{project_id}/documents/{document_id}"): ("project", "project.content.upload"),
    # INPROOM-146
    ("GET", "/v1/connections/attention"): ("tenant", "tenant.connection.manage"),
    ("GET", "/v1/tenant/model-defaults"): ("tenant", "tenant.read"),  # INPROOM-250
    ("PUT", "/v1/tenant/model-defaults"): ("tenant", "tenant.model_policy.manage"),
    ("GET", "/v1/tenant/model-budget"): ("tenant", "tenant.read"),  # INPROOM-256
    ("PUT", "/v1/tenant/model-budget"): ("tenant", "tenant.model_policy.manage"),
    ("GET", "/v1/tenant/model-usage"): ("tenant", "audit.read"),
    ("GET", "/v1/projects/{project_id}/models/usage"): ("project", "project.read"),
    # INPROOM-240
    ("POST", "/v1/model-keys"): ("tenant", "tenant.model_key.manage"),
    ("GET", "/v1/process-definitions"): ("tenant", "tenant.read"),  # INPROOM-274
    ("GET", "/v1/process-definitions/schema"): ("tenant", "tenant.read"),
    ("GET", "/v1/process-definitions/{key}/versions/{version}"): ("tenant", "tenant.read"),
    ("POST", "/v1/process-definitions/validate"): ("tenant", "tenant.read"),
    ("POST", "/v1/process-definitions"): ("tenant", "tenant.process.manage"),
    ("GET", "/v1/projects/{project_id}/processes"): ("project", "project.read"),  # INPROOM-275
    # INPROOM-281: process instances. Stage routes need project access; the stage's roles decide (2026-12-05).
    ("POST", "/v1/projects/{project_id}/process-instances"): ("project", "process.execute"),
    ("GET", "/v1/projects/{project_id}/process-instances"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/process-instances/{instance_id}"): ("project", "project.read"),
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/evidence"): (
        "project",
        "project.read",
    ),
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/events"): ("project", "project.read"),
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/votes"): ("project", "project.read"),
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/hold"): (
        "project",
        "project.settings.update",
    ),
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/resume"): (
        "project",
        "project.settings.update",
    ),
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/cancel"): (
        "project",
        "project.settings.update",
    ),
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/settle"): (
        "project",
        "project.settings.update",
    ),
    ("POST", "/v1/projects/{project_id}/process-instances/migrate"): ("project", "project.settings.update"),
    # INPROOM-285: the proposer of the stage or a project admin submits; reading is project access.
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/proposals"): (
        "project",
        "project.read",
    ),
    ("GET", "/v1/projects/{project_id}/process-instances/{instance_id}/proposals"): (
        "project",
        "project.read",
    ),
    ("GET", "/v1/projects/{project_id}/process-instances/{instance_id}/proposals/{version}"): (
        "project",
        "project.read",
    ),
    # INPROOM-292: the broker then checks the stage, the caller on it and the tool's own permission.
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/tools/{tool}"): (
        "project",
        "project.read",
    ),
    ("GET", "/v1/projects/{project_id}/process-instances/{instance_id}/tools"): ("project", "project.read"),
    # INPROOM-300: evidence and audit query and export
    ("GET", "/v1/projects/{project_id}/evidence"): ("project", "audit.read"),
    ("GET", "/v1/projects/{project_id}/evidence/export"): ("project", "audit.read"),
    ("GET", "/v1/projects/{project_id}/evidence/{chain}"): ("project", "audit.read"),
    ("GET", "/v1/projects/{project_id}/audit-events"): ("project", "audit.read"),
    ("GET", "/v1/projects/{project_id}/audit-events/export"): ("project", "audit.read"),
    ("GET", "/v1/evidence/export"): ("tenant", "audit.read"),
    ("GET", "/v1/audit-events"): ("tenant", "audit.read"),
    ("GET", "/v1/audit-events/export"): ("tenant", "audit.read"),
    ("GET", "/v1/tenant/audit-retention"): ("tenant", "audit.read"),  # INPROOM-301
    ("PUT", "/v1/tenant/audit-retention"): ("tenant", "tenant.audit_retention.manage"),
    ("GET", "/v1/model-keys"): ("tenant", "tenant.model_key.manage"),
    ("GET", "/v1/model-keys/{key_id}"): ("connection", "tenant.model_key.manage"),
    ("PUT", "/v1/model-keys/{key_id}/secret"): ("connection", "tenant.model_key.manage"),
    ("POST", "/v1/model-keys/{key_id}/revoke"): ("connection", "tenant.model_key.manage"),
    ("PUT", "/v1/model-keys/{key_id}/grants/{project_id}"): ("connection", "tenant.model_key.manage"),
    ("DELETE", "/v1/model-keys/{key_id}/grants/{project_id}"): ("connection", "tenant.model_key.manage"),
    ("GET", "/v1/connections/{connection_id}/sources"): ("connection", "tenant.connection.manage"),
    ("GET", "/v1/connections/{connection_id}/impact"): ("connection", "tenant.connection.manage"),
    ("POST", "/v1/connections/{connection_id}/adopt"): ("connection", "tenant.connection.manage"),
    # INPROOM-145
    ("POST", "/v1/projects/{project_id}/sources/{kind}/{source_id}/exclude"): (
        "project",
        "project.source.manage",
    ),
    ("POST", "/v1/projects/{project_id}/sources/{kind}/{source_id}/include"): (
        "project",
        "project.source.manage",
    ),
    # INPROOM-305: requirement drafts
    ("POST", "/v1/projects/{project_id}/requirements"): ("project", "project.requirements.edit"),
    ("GET", "/v1/projects/{project_id}/requirements"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/requirements/{draft_id}"): ("project", "project.read"),
    ("PATCH", "/v1/projects/{project_id}/requirements/{draft_id}"): ("project", "project.requirements.edit"),
    ("POST", "/v1/projects/{project_id}/requirements/{draft_id}/documents"): (
        "project",
        "project.requirements.edit",
    ),
    ("POST", "/v1/projects/{project_id}/requirements/{draft_id}/documents/link"): (
        "project",
        "project.requirements.edit",
    ),
    ("PUT", "/v1/projects/{project_id}/requirements/{draft_id}/documents/{document_id}"): (
        "project",
        "project.requirements.edit",
    ),
    ("DELETE", "/v1/projects/{project_id}/requirements/{draft_id}/documents/{document_id}"): (
        "project",
        "project.requirements.edit",
    ),
    ("GET", "/v1/projects/{project_id}/requirements/{draft_id}/revisions"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/requirements/{draft_id}/revisions/{n}"): ("project", "project.read"),
    # INPROOM-306: analyses, review, notes and baselines
    ("POST", "/v1/projects/{project_id}/requirements/{draft_id}/analyses"): (
        "project",
        "project.requirements.edit",
    ),
    ("GET", "/v1/projects/{project_id}/requirements/{draft_id}/analyses"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/requirements/{draft_id}/analyses/{analysis_id}"): (
        "project",
        "project.read",
    ),
    ("PATCH", "/v1/projects/{project_id}/requirements/{draft_id}/analyses/{analysis_id}/items/{item_id}"): (
        "project",
        "project.requirements.edit",
    ),
    ("POST", "/v1/projects/{project_id}/requirements/{draft_id}/analyses/{analysis_id}/items"): (
        "project",
        "project.requirements.edit",
    ),
    (
        "PATCH",
        "/v1/projects/{project_id}/requirements/{draft_id}/analyses/{analysis_id}/findings/{finding_id}",
    ): (
        "project",
        "project.requirements.edit",
    ),
    ("POST", "/v1/projects/{project_id}/requirements/{draft_id}/notes"): (
        "project",
        "project.requirements.edit",
    ),
    ("GET", "/v1/projects/{project_id}/requirements/{draft_id}/notes"): ("project", "project.read"),
    ("POST", "/v1/projects/{project_id}/requirements/{draft_id}/approve"): (
        "project",
        "project.requirements.approve",
    ),
    ("GET", "/v1/projects/{project_id}/requirements/{draft_id}/baselines"): ("project", "project.read"),
    ("GET", "/v1/projects/{project_id}/requirements/{draft_id}/baseline"): ("project", "project.read"),
    # INPROOM-313: the breakdown tree
    **{route: ("project", permission) for route, permission in breakdown_routes.ROUTES.items()},
    **{route: ("project", permission) for route, permission in sprint_routes.ROUTES.items()},  # INPROOM-352
    **{
        route: ("project", permission) for route, permission in readiness_routes.ROUTES.items()
    },  # INPROOM-355
}
# Audit action recorded for a denial when it differs from the permission (listing projects of a workspace
# the caller cannot see is audited as a project read).
AUDIT_ACTION = {("GET", "/v1/workspaces/{workspace_id}/projects"): "project.read"}
TESTED = [r for r, (level, _) in ROUTE_RULES.items() if level not in ("public", "self", "webhook")]
SUCCESS = {"GET": "200", "PATCH": "200", "PUT": "200", "DELETE": "204", "POST": "200"}
# Routes whose success is 202 Accepted (work queued, not done): INPROOM-144 reconcile-now.
ACCEPTED = {
    ("POST", "/v1/projects/{project_id}/sources/{kind}/{source_id}/reconcile"),
    ("POST", "/v1/projects/{project_id}/content/invalidate"),  # INPROOM-159: rebuild queued
    ("POST", "/v1/projects/{project_id}/knowledge/refresh"),  # INPROOM-189: full reconciles queued
    ("POST", "/v1/projects/{project_id}/knowledge/reindex"),  # INPROOM-206: re-embedding queued
    ("POST", "/v1/projects/{project_id}/requirements/{draft_id}/analyses"),  # INPROOM-306: analysis queued
}
# Routes whose success is 201 Created (INPROOM-165 uploads).
CREATED = {
    ("POST", "/v1/projects/{project_id}/documents"),
    ("POST", "/v1/projects/{project_id}/graph/edges"),
    ("POST", "/v1/projects/{project_id}/memory/snapshots"),
    ("POST", "/v1/projects/{project_id}/process-instances"),  # INPROOM-281
    ("POST", "/v1/projects/{project_id}/requirements"),  # INPROOM-305
    ("POST", "/v1/projects/{project_id}/requirements/{draft_id}/analyses/{analysis_id}/items"),  # INPROOM-306
    ("POST", "/v1/projects/{project_id}/requirements/{draft_id}/notes"),
    ("POST", "/v1/projects/{project_id}/requirements/{draft_id}/approve"),
    *breakdown_routes.CREATED,  # INPROOM-313
}
ACCEPTED |= breakdown_routes.ACCEPTED  # INPROOM-314: a generation run queued
ACCEPTED |= readiness_routes.ACCEPTED  # INPROOM-355: a readiness run queued
# Tenant POSTs that create nothing: success is 200 (INPROOM-274 validation).
CHECKS = {("POST", "/v1/process-definitions/validate")}
# Idempotent creates (INPROOM-225): once created, an identical repeat returns 200 with the existing resource.
IDEMPOTENT_CREATE = {("POST", "/v1/projects/{project_id}/memory/snapshots")}
# Authorized callers reach a business rule instead of success: adopt needs a REVOKED same-site connection,
# which the shared world does not have, so 409 ADOPT_NOT_ALLOWED is the authorized outcome (INPROOM-146).
BUSINESS_RULE = {
    ("POST", "/v1/connections/{connection_id}/adopt"): "409",
    # The shared world's project is a NEW project: authorized callers get 409 NOT_A_MIGRATION_PROJECT.
    # No model is configured in the shared world: 422 MODEL_UNKNOWN (INPROOM-240).
    ("PUT", "/v1/model-keys/{key_id}/grants/{project_id}"): "422",
    ("PUT", "/v1/projects/{project_id}/migration"): "409",
    ("POST", "/v1/projects/{project_id}/migration/scan"): "409",
    ("POST", "/v1/projects/{project_id}/migration/confirm"): "409",
    ("POST", "/v1/projects/{project_id}/models/tasks/{task}"): "503",  # no model is configured (INPROOM-236)
    ("GET", "/v1/projects/{project_id}/migration/drift"): "409",  # no baseline in the shared world
    # The shared world indexes no code: an authorized file lookup is 404 CODE_NOT_FOUND (INPROOM-175).
    ("GET", "/v1/projects/{project_id}/code/files"): "404",
    # INPROOM-281: the stage routes send a stale expected_entry (409 PROCESS_STATE_CHANGED); the world's
    # instance is active, so resume is 409 PROCESS_NOT_HELD and settle 409 PROCESS_NOTHING_TO_SETTLE.
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/evidence"): "409",
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/events"): "409",
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/votes"): "409",
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/resume"): "409",
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/settle"): "409",
    # INPROOM-285: a stale expected_entry (409); the world's instance has no proposal version 1 (404).
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/proposals"): "409",
    ("GET", "/v1/projects/{project_id}/process-instances/{instance_id}/proposals/{version}"): "404",
    # INPROOM-292: a stale expected_entry (409) before any stage or tool check.
    ("POST", "/v1/projects/{project_id}/process-instances/{instance_id}/tools/{tool}"): "409",
    # INPROOM-300: the shared world has no evidence chain named in the path.
    ("GET", "/v1/projects/{project_id}/evidence/{chain}"): "404",
    # The shared world never runs the derive job: authorized readers get 409 NOT_PARSED (INPROOM-167).
    (
        "GET",
        "/v1/projects/{project_id}/content/{kind}/{source_id}/{external_id}/revisions/{seq}/document",
    ): "409",
}
BUSINESS_RULE |= breakdown_routes.BUSINESS_RULE  # INPROOM-315: matching is for MIGRATION projects
BUSINESS_RULE |= readiness_routes.BUSINESS_RULE  # INPROOM-357: the world's story has no stored record

# actor -> (token roles, project membership role or None, same tenant?)
ACTORS: dict[str, tuple[tuple[str, ...], str | None, bool]] = {
    **{f"member:{r}": ((), r, True) for r in policy.PROJECT_ROLES},
    "tenant_admin (not a member)": (("tenant_admin",), None, True),
    "auditor (not a member)": (("auditor",), None, True),
    "tenant member, not in project": ((), None, True),
    "token claims developer, not in project": (("developer", "project_admin"), None, True),
    "other tenant's tenant_admin": (("tenant_admin",), None, False),
    # INPROOM-99: an auditor who is also a project member stays read-only, whatever the project role.
    **{f"auditor + member:{r}": (("auditor",), r, True) for r in policy.PROJECT_ROLES},
}

# Default runs test the permission BOUNDARY of every route; INPROOM_FULL_MATRIX=1 (make test-full, nightly CI)
# runs every actor on every route. Every role x permission pair is always covered by test_authz_policy.py.
FULL_MATRIX = os.environ.get("INPROOM_FULL_MATRIX") == "1"


def boundary_actors(route: tuple[str, str]) -> list[str]:
    level, permission = ROUTE_RULES[route]
    if level != "project":
        return ["tenant_admin (not a member)", "tenant member, not in project", "other tenant's tenant_admin"]
    holders = EXPECTED[permission]
    least_allowed = next(r for r in reversed(policy.PROJECT_ROLES) if r in holders)
    strongest_denied = next((r for r in policy.PROJECT_ROLES if r not in holders), None)
    actors = [f"member:{least_allowed}"]
    if strongest_denied:
        actors.append(f"member:{strongest_denied}")
    actors += ["token claims developer, not in project", "other tenant's tenant_admin"]
    if policy.PROJECT_PERMISSIONS[permission] != policy.Kind.READ:
        actors.append("auditor + member:project_admin")  # INPROOM-99 regression on every write route
    return actors


CASES = [
    (method, path, actor)
    for method, path in TESTED
    for actor in (list(ACTORS) if FULL_MATRIX else boundary_actors((method, path)))
]


def test_every_route_has_an_rbac_rule():
    missing = app_routes() - ROUTE_RULES.keys()
    stale = ROUTE_RULES.keys() - app_routes()
    assert not missing, f"Add RBAC rules and cases for: {sorted(missing)}"
    assert not stale, f"ROUTE_RULES lists routes that no longer exist: {sorted(stale)}"


@dataclass
class World:
    tenant: uuid.UUID
    workspace: dict
    project: dict
    owner: dict
    connection: dict
    jira: dict
    jira_source: dict
    confluence: dict
    confluence_source: dict
    document: dict
    twin: str = ""  # INPROOM-218: a second copy of the document (an extracted `duplicates` edge)
    edge_id: int = 0  # that edge, to review
    model_key: str = ""  # INPROOM-240
    instance: str = ""  # INPROOM-281: an STLC process instance
    draft: str = ""  # INPROOM-305: a requirement draft
    draft_document: str = ""  # ...and a document uploaded into it
    analysis: tuple[str, str, str] = ("", "", "")  # INPROOM-306: a succeeded analysis, its item and finding
    node: str = ""  # INPROOM-313: a breakdown Epic (with a Story and a Subtask)
    run: tuple[str, str] = ("", "")  # INPROOM-314: a finished run and its pending suggestion
    review: str = ""  # INPROOM-324: a closed breakdown review of that tree
    publish: str = ""  # INPROOM-331: a finished publish run of that review
    sprint: str = ""  # INPROOM-352: an active sprint of the Jira source
    readiness_run: str = ""  # INPROOM-355: a settled readiness run of that sprint


WORLD_DOCUMENT = ("world.md", b"# World document")  # PUT re-sends these bytes: same seq, repeatable


# Building a world costs ~1 s. Every case that cannot change it (a read, or a call the actor is denied)
# shares one per session. A write expected to succeed gets a fresh world, as do the other tests and every
# case in the full matrix. Tokens are re-minted per test: each test's app trusts the same session key.
_SHARED: dict[str, World] = {}


def _mutates(request) -> bool:
    if request.node.originalname != "test_route_x_role" or FULL_MATRIX:
        return True
    method, path, actor = (request.node.callspec.params[k] for k in ("method", "path", "actor"))
    if method == "GET":
        return False
    roles, member, same = ACTORS[actor]
    level, permission = ROUTE_RULES[(method, path)]
    return _expected(method, level, permission, roles, member, same) not in ("403", "404")


@pytest.fixture(autouse=True)
def provider_accepts_model_keys(monkeypatch):
    """The matrix is about roles; what the provider says: test_model_keys_integration."""
    monkeypatch.setattr("app.modules.model_keys._verify", lambda *a: True)


@pytest.fixture
def world(request, db_client, tokens, fake_github, fake_jira, fake_confluence):
    if _mutates(request):
        return _build_world(db_client, tokens)
    if "read" not in _SHARED:
        _SHARED["read"] = _build_world(db_client, tokens)
    shared = _SHARED["read"]
    owner = bearer(tokens.mint(tenant_id=shared.tenant, user_id="owner", roles=["tenant_admin"]))
    return replace(shared, owner=owner)


def _build_world(db_client, tokens) -> World:
    tenant = uuid.uuid4()
    owner = bearer(tokens.mint(tenant_id=tenant, user_id="owner", roles=["tenant_admin"]))
    ws = db_client.post("/v1/workspaces", json={"slug": "main", "name": "Main"}, headers=owner).json()
    project = db_client.post(
        f"/v1/workspaces/{ws['id']}/projects", json={"key": "SECRET", "name": "Secret project"}, headers=owner
    ).json()
    # A second member ("target") that member-management routes act on.
    target = bearer(tokens.mint(tenant_id=tenant, user_id="target", roles=[]))
    assert db_client.get("/v1/me", headers=target).status_code == 200
    r = db_client.put(
        f"/v1/projects/{project['id']}/members/target", json={"roles": ["viewer"]}, headers=owner
    )
    assert r.status_code == 200, r.text
    # A Git connection with acme/api (repo 1) selected: DELETE acts on it, PUT selects acme/web (repo 2).
    connection = db_client.post(
        "/v1/connections", json={"display_name": "GitHub", "token": VALID_TOKEN}, headers=owner
    ).json()
    r = db_client.put(
        f"/v1/projects/{project['id']}/sources/repositories/{connection['id']}/1", json={}, headers=owner
    )
    assert r.status_code == 200, r.text
    # A Jira connection with ABC selected: DELETE removes ABC, PUT selects NOEP.
    jira = db_client.post(
        "/v1/connections",
        json={
            "provider": "jira",
            "display_name": "Jira",
            "base_url": "https://acme.atlassian.net",
            "email": fj.EMAIL,
            "token": fj.VALID_TOKEN,
        },
        headers=owner,
    ).json()
    r = db_client.put(f"/v1/projects/{project['id']}/sources/jira/{jira['id']}:ABC", headers=owner)
    assert r.status_code == 200, r.text
    jira_source = r.json()
    # A Confluence connection with ENG (approved pages) selected: DELETE removes ENG, PUT selects HR.
    confluence = db_client.post(
        "/v1/connections",
        json={
            "provider": "confluence",
            "display_name": "Confluence",
            "base_url": "https://acme.atlassian.net",
            "email": fc.EMAIL,
            "token": fc.VALID_TOKEN,
        },
        headers=owner,
    ).json()
    r = db_client.put(
        f"/v1/projects/{project['id']}/sources/confluence/{confluence['id']}:ENG",
        json={"required_labels": ["approved"]},
        headers=owner,
    )
    assert r.status_code == 200, r.text
    space = r.json()["source"]
    doc = db_client.post(
        f"/v1/projects/{project['id']}/documents", files={"file": WORLD_DOCUMENT}, headers=owner
    )
    assert doc.status_code == 201, doc.text
    twin = db_client.post(
        f"/v1/projects/{project['id']}/documents",
        files={"file": ("twin.md", WORLD_DOCUMENT[1])},
        headers=owner,
    )
    assert twin.status_code == 201, twin.text
    from sqlalchemy import select

    from app.content import graph  # INPROOM-217/218: graph nodes, and a duplicates edge to review
    from app.db import tenant_session
    from app.db_schema import graph_edges

    graph.run(tenant, uuid.UUID(project["id"]))
    with tenant_session(tenant) as conn:
        edge_id = (
            conn.execute(select(graph_edges.c.id).where(graph_edges.c.kind == "duplicates")).scalars().first()
        )
    assert edge_id, "the world's twin documents state a duplicates edge"
    snapshot = db_client.post(
        f"/v1/projects/{project['id']}/memory/snapshots", json={"reason": "world"}, headers=owner
    )
    assert snapshot.status_code == 201, snapshot.text  # version 1, for the read routes (INPROOM-225)
    return World(
        tenant,
        ws,
        project,
        owner,
        connection,
        jira,
        jira_source,
        confluence,
        space,
        doc.json(),
        twin.json()["document_id"],
        edge_id,
        str(seed_key(tenant)),
        process_routes.start(db_client, project["id"], owner),
        *(drafted := _draft(db_client, project["id"], owner)),
        seed_analysis(tenant, project["id"], drafted[0]),
        (node := breakdown_routes.seed_tree(db_client, project["id"], owner)),
        breakdown_routes.seed_run(tenant, project["id"]) if node else ("", ""),
        (review := breakdown_routes.seed_review(tenant, project["id"]) if node else ""),
        breakdown_routes.seed_publish(tenant, project["id"], review) if review else "",
        (sprint := sprint_routes.seed_sprint(tenant, project["id"], jira_source["id"])),
        readiness_routes.seed_run(tenant, project["id"], jira_source["id"], sprint),
    )


def _draft(client, project_id: str, owner: dict) -> tuple[str, str]:
    base = f"/v1/projects/{project_id}/requirements"
    r = client.post(base, json={"title": "World draft", "text": "The world's requirements"}, headers=owner)
    assert r.status_code == 201, r.text
    draft = r.json()["id"]
    r = client.post(f"{base}/{draft}/documents", files={"files": DRAFT_DOCUMENT}, headers=owner)
    assert r.status_code == 200 and r.json()["files"][0]["outcome"] == "added", r.text
    return draft, r.json()["files"][0]["document_id"]


def _draft_ready(client, world: World) -> dict:
    """Whatever ran before: the world's document is in the draft again. Returns the draft."""
    base = f"/v1/projects/{world.project['id']}/requirements/{world.draft}"
    r = client.post(f"{base}/documents/link", json={"document_id": world.draft_document}, headers=world.owner)
    assert r.status_code == 200, r.text
    return r.json()


def _tenant_allows(roles: tuple[str, ...], permission: str) -> bool:
    allowed = TENANT_EXPECTED[permission]
    return "*" in allowed or bool(allowed & set(roles))


def _project_permissions(roles: tuple[str, ...], member: str | None) -> set[str] | None:
    """None = project not visible to this actor."""
    granted: set[str] = set()
    visible = False
    if member:
        visible = True
        granted |= {perm for perm, holders in EXPECTED.items() if member in holders}
    for role in roles:
        if role in TENANT_ROLE_IN_PROJECT:  # project role names in the token grant nothing
            visible = True
            granted |= TENANT_ROLE_IN_PROJECT[role]
    if "auditor" in roles and "tenant_admin" not in roles:
        granted &= AUDITOR_CAP  # agreed rule: auditors are read-only everywhere
    return granted if visible else None


def _expected(
    method: str, level: str, permission: str, roles: tuple[str, ...], member: str | None, same: bool
):
    ok = "201" if (method, level) in {("POST", "tenant"), ("POST", "workspace")} else SUCCESS[method]
    if level == "tenant":
        return ok if _tenant_allows(roles, permission) else "403"
    if level in ("workspace", "connection"):
        if not _tenant_allows(roles, permission):
            return "403"
        return ok if same else "404"
    granted = _project_permissions(roles, member) if same else None
    if granted is None:
        return "404"
    return ok if permission in granted else "403"


def _pick(path: str, git: dict, jira: dict, confluence: dict) -> dict:
    """The connection a route acts on: Jira and Confluence routes need their own provider's connection."""
    if "/jira" in path:
        return jira
    if "/confluence" in path or path.endswith(("/webhook-secret", "/adopt")):
        return confluence
    return git


def _call(client, method, path, world: World, headers):
    requirements = "/requirements/{draft_id}" in path
    draft = _draft_ready(client, world) if requirements else {}
    template = path.replace("{document_id}", world.draft_document) if requirements else path
    if readiness_routes.is_readiness(path):  # INPROOM-355: {run_id} is a readiness run here
        template = template.replace("{run_id}", world.readiness_run)
    url = template.format(
        workspace_id=world.workspace["id"],
        project_id=world.project["id"],
        user_id="target",
        version=1,
        connection_id=_pick(path, world.connection, world.jira, world.confluence)["id"],
        repo_id="2" if method == "PUT" else "1",
        ref=(
            f"{world.confluence['id']}:{'HR' if method == 'PUT' else 'ENG'}"
            if "/confluence" in path
            else f"{world.jira['id']}:{'NOEP' if method == 'PUT' else 'ABC'}"
        ),
        source_id=(
            world.confluence_source if ("/confluence" in path or "{kind}" in path) else world.jira_source
        )["id"],
        page_id="101",
        kind="confluence",
        external_id="101",
        seq=1,
        document_id=world.document["document_id"],
        key="sdlc" if path.startswith("/v1/process-definitions/") else f"doc:{world.document['document_id']}",
        edge_id=world.edge_id,
        task="knowledge.answer@1",
        tool="knowledge.retrieve",
        key_id=world.model_key,
        instance_id=world.instance,
        chain="write:00000000-0000-0000-0000-000000000000:jira.write",
        draft_id=world.draft,
        n=1,
        analysis_id=world.analysis[0],
        item_id=world.analysis[1],
        finding_id=world.analysis[2],
        node_id=world.node,
        run_id=world.run[0],
        suggestion_id=world.run[1],
        review_id=world.review,
        publish_run_id=world.publish,
        sprint_id=world.sprint,
        item_ref="E-matrix",
        issue_id=readiness_routes.STORY,
    )
    if path.endswith("/export"):  # INPROOM-300: an export needs a bounded range
        url += "?from=2026-01-01T00:00:00Z&to=2026-02-01T00:00:00Z"
    if path.startswith("/v1/connections/{connection_id}/") and path.endswith(
        ("/repositories", "/projects", "/spaces")
    ):
        url += f"?project_id={world.project['id']}"
    if path.endswith("/graph/trace"):
        url += f"?key=doc:{world.document['document_id']}"
    if path.endswith("/code/search"):
        url += "?q=handler"
    if path.endswith("/memory/snapshots/{version}/diff"):
        url += "?against=1"
    if path.endswith("/code/files"):
        url += "?repository=acme/api&branch=main&path=src/app.py"
    kwargs: dict = {"headers": dict(headers)}
    if (body := process_routes.instance_body(method, path)) is not None:
        kwargs["json"] = body
        kwargs["headers"]["Idempotency-Key"] = uuid.uuid4().hex
    elif (body := requirements_body(method, path)) is not None:
        kwargs.update(body)
        if path.endswith("/link"):
            kwargs["json"] = {"document_id": world.draft_document}
        if path.endswith("/analyses") and method == "POST":
            kwargs["json"] = {"revision": draft["revision"]}
        if method == "PATCH" and ("/items/" in path or "/findings/" in path):
            kwargs["headers"]["If-Match"] = '"1"'  # a fresh world for every write expected to succeed
        elif method == "PATCH" or path.endswith("/approve"):
            kwargs["headers"]["If-Match"] = f'"{draft["version"]}"'
        elif method == "PUT":
            kwargs["headers"]["If-Match"] = '"1"'
    elif (body := readiness_routes.body(method, path, world.sprint)) is not None:
        kwargs.update(body)
    elif (body := breakdown_routes.breakdown_body(method, path, world.jira_source["id"])) is not None:
        kwargs.update(body)
        if path.endswith("/runs"):
            kwargs["json"]["node_id"] = world.node
        if path.endswith(("/decision", "/match")):
            kwargs["headers"]["If-Match"] = '"1"'  # a fresh world for every decision expected to succeed
        if method in ("PUT", "PATCH") or "/link/" in path or path.endswith(("/remove", "/move", "/restore")):
            tree, nodes = breakdown_routes.current_versions(client, world.project["id"], world.owner)
            kwargs["headers"]["If-Match"] = f'"{tree if method == "PUT" else nodes[world.node]}"'
        if path.endswith("/batch"):
            _, nodes = breakdown_routes.current_versions(client, world.project["id"], world.owner)
            kwargs["json"]["operations"][0] |= {"node_id": world.node, "version": nodes[world.node]}
    elif method == "POST" and path == "/v1/connections":
        kwargs["json"] = {"display_name": f"c-{uuid.uuid4().hex[:8]}", "token": VALID_TOKEN}
    elif method == "PUT" and path == "/v1/tenant/model-defaults":
        kwargs["json"] = {"policy": "cloud_allowed"}
        kwargs["headers"]["If-Match"] = '"0"'
    elif method == "PUT" and path == "/v1/tenant/model-budget":
        kwargs["json"] = {"monthly_tokens": 1000}
        kwargs["headers"]["If-Match"] = '"0"'
    elif method == "PUT" and path == "/v1/tenant/audit-retention":
        kwargs["json"] = {"retention_years": 7}
    elif method == "POST" and path.startswith("/v1/process-definitions"):  # INPROOM-274: a new key each time
        from tests.test_process_definitions_unit import MINIMAL

        kwargs["json"] = {
            "source": json.dumps(MINIMAL | {"key": f"m-{uuid.uuid4().hex[:8]}"}),
            "format": "json",
        }
        kwargs["headers"]["Idempotency-Key"] = uuid.uuid4().hex
    elif method == "POST" and path == "/v1/model-keys":
        kwargs["json"] = KEY_BODY | {"name": f"k-{uuid.uuid4().hex[:8]}"}
        kwargs["headers"]["Idempotency-Key"] = uuid.uuid4().hex
    elif method == "PUT" and path.endswith("/secret"):
        kwargs["json"] = {"key": KEY_BODY["key"]}
        kwargs["headers"]["If-Match"] = '"1"'
    elif method == "PUT" and "/grants/" in path:
        kwargs["json"] = {"models": ["main"]}
    elif method == "PUT" and path.endswith("/credential"):
        kwargs["json"] = {"token": OTHER_TOKEN}
    elif method == "PUT" and "/sources/repositories/" in path:
        kwargs["json"] = {"branches": []}
    elif method == "POST" and path == "/v1/workspaces":
        kwargs["json"] = {"slug": f"ws-{uuid.uuid4().hex[:8]}", "name": "New"}
    elif method == "POST" and path.endswith("/lifecycle"):
        kwargs["json"] = {"action": "archive", "reason": "matrix"}
    elif method == "POST" and path.endswith("/projects"):
        kwargs["json"] = {"key": "N" + uuid.uuid4().hex[:6].upper(), "name": "New project"}
    elif method == "PATCH":
        kwargs["json"] = {"name": "Renamed"}
        kwargs["headers"]["If-Match"] = f'"{world.project["version"]}"'
    elif method == "POST" and path.endswith("/adopt"):
        kwargs["json"] = {"from_connection_id": world.connection["id"]}
    elif method == "PUT" and path.endswith("/policy"):
        kwargs["json"] = {"tier": "trusted", "classification": "internal", "reason": "matrix"}
        kwargs["headers"]["If-Match"] = '"0"'
    elif method == "POST" and path.endswith("/provenance/resolve"):
        kwargs["json"] = {
            "citations": [
                {
                    "kind": "confluence",
                    "source_id": world.confluence_source["id"],
                    "external_id": "101",
                    "seq": 1,
                }
            ]
        }
    elif method == "POST" and path.endswith("/documents"):
        kwargs["files"] = {"file": ("new.md", b"# New document")}
    elif method == "PUT" and "/documents/" in path:
        kwargs["files"] = {"file": WORLD_DOCUMENT}
        kwargs["headers"]["If-Match"] = '"1"'
    elif method == "POST" and path.endswith("/content/invalidate"):
        kwargs["json"] = {
            "kind": "confluence",
            "source_id": world.confluence_source["id"],
            "reason": "matrix",
        }
    elif method == "POST" and path.endswith("/migration/confirm"):
        kwargs["headers"]["If-Match"] = '"1"'
    elif method == "PUT" and path.endswith("/migration"):
        kwargs["json"] = {"jira_source_id": world.jira_source["id"]}
    elif method == "POST" and path.endswith("/knowledge/reindex"):
        kwargs["json"] = {"scope": "embeddings", "reason": "matrix"}
    elif method == "POST" and path.endswith(("/knowledge/search", "/knowledge/retrieve")):
        kwargs["json"] = {"query": "architecture"}
    elif method == "POST" and path.endswith("/graph/edges"):
        doc = f"doc:{world.document['document_id']}"
        kwargs["json"] = {
            "from_key": doc,
            "kind": "matrix_link",
            "to_key": f"doc:{world.twin}",
            "reason": "m",
        }
    elif method == "POST" and path.endswith("/review"):
        kwargs["json"] = {"action": "confirm", "reason": "matrix"}
    elif method == "POST" and path.endswith("/tasks/{task}"):
        kwargs["json"] = {"question": "matrix"}
        kwargs["headers"]["Idempotency-Key"] = uuid.uuid4().hex
    elif method == "POST" and path.endswith("/memory/snapshots"):
        kwargs["json"] = {"reason": "matrix"}
    elif method == "POST" and path.endswith("/knowledge/refresh"):
        kwargs["json"] = {"reason": "matrix"}
    elif method == "PUT" and path.endswith("/security"):  # the default policy: idempotent for every actor
        kwargs["json"] = {"include_secured": False, "allowed_levels": [], "reason": "matrix"}
        kwargs["headers"]["If-Match"] = f'"{world.jira_source["version"]}"'
    elif method == "PUT" and path.endswith("/mapping"):
        kwargs["json"] = {"fields": {"acceptance_criteria": fj.TEAM}}
        kwargs["headers"]["If-Match"] = '"1"'
    elif method == "PUT" and ("/sources/jira/" in path or "/sources/confluence/" in path):
        pass  # selection without a body (Confluence: no filters)
    elif method == "PUT" and path.endswith("/settings"):
        kwargs["json"] = {"settings": {"write_mode": "draft_only"}, "change_note": "matrix"}
        kwargs["headers"]["If-Match"] = '"1"'
    elif method == "PUT":
        kwargs["json"] = {"roles": ["tester"]}
    return client.request(method, url, **kwargs)


def _denials(owner_engine, tenant, actor_id):
    with owner_engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT action, project_id FROM audit_events "
                "WHERE tenant_id=:t AND actor_id=:a AND outcome='DENIED'"
            ),
            {"t": tenant, "a": actor_id},
        ).all()


@pytest.mark.parametrize(("method", "path", "actor"), CASES, ids=[f"{m} {p} [{a}]" for m, p, a in CASES])
def test_route_x_role(db_client, tokens, world, owner_engine, method, path, actor):
    roles, member, same = ACTORS[actor]
    level, permission = ROUTE_RULES[(method, path)]
    tenant = world.tenant if same else uuid.uuid4()
    actor_id = f"actor-{uuid.uuid4().hex[:8]}"
    headers = bearer(tokens.mint(tenant_id=tenant, user_id=actor_id, roles=list(roles)))
    if member:
        assert db_client.get("/v1/me", headers=headers).status_code == 200
        r = db_client.put(
            f"/v1/projects/{world.project['id']}/members/{actor_id}",
            json={"roles": [member]},
            headers=world.owner,
        )
        assert r.status_code == 200, r.text

    expected = _expected(method, level, permission, roles, member, same)
    if expected == "200" and (method, path) in CREATED:
        expected = "201"
    if expected == "200" and (method, path) in ACCEPTED:
        expected = "202"
    if expected == "201" and (method, path) in CHECKS:
        expected = "200"
    business = expected in ("200", "201") and (method, path) in BUSINESS_RULE
    if business:
        expected = BUSINESS_RULE[(method, path)]
    r = _call(db_client, method, path, world, headers)
    if expected == "201" and (method, path) in IDEMPOTENT_CREATE and r.status_code == 200:
        expected = "200"  # an earlier authorized actor created it; the repeat is the same success
    record_rbac(f"{method} {path}", actor, expected, str(r.status_code))
    assert str(r.status_code) == expected, (actor, r.text)

    denials = _denials(owner_engine, tenant, actor_id)
    if expected in ("403", "404") and not business:
        body = r.json()
        assert body["code"] == ("FORBIDDEN" if expected == "403" else "NOT_FOUND")
        if expected == "403":
            assert body["required_permission"] == permission
        # Exactly one DENIED audit in the caller's own tenant, naming the permission that was checked.
        assert [a for a, _ in denials] == [AUDIT_ACTION.get((method, path), permission)], denials
        assert "Secret project" not in r.text and "SECRET" not in r.text
    elif business and method == "POST" and "/tools/" in path:
        # INPROOM-298 audits stale-entry business refusals even after project access succeeds.
        assert r.json()["code"] == "PROCESS_STATE_CHANGED"
        assert denials == [("tool.call", uuid.UUID(world.project["id"]))]
    else:
        assert denials == []


# ---------------------------------------------------------------- revocation (AC 2, 3)

PROJECT_ROUTES = [r for r in TESTED if ROUTE_RULES[r][0] == "project"]
# Revocation is enforced in one place (authorize): by default a read, an admin write and a settings write
# prove it; the full run covers every project route.
REVOCATION_SAMPLE = [
    ("GET", "/v1/projects/{project_id}"),
    ("PATCH", "/v1/projects/{project_id}"),
    ("PUT", "/v1/projects/{project_id}/settings"),
]
REVOCATION_ROUTES = PROJECT_ROUTES if FULL_MATRIX else REVOCATION_SAMPLE


@pytest.mark.parametrize(
    ("method", "path"), REVOCATION_ROUTES, ids=[f"{m} {p}" for m, p in REVOCATION_ROUTES]
)
def test_removed_member_loses_every_route_with_unexpired_token(db_client, tokens, world, method, path):
    headers = bearer(tokens.mint(tenant_id=world.tenant, user_id="leaver", roles=[]))
    db_client.get("/v1/me", headers=headers)
    url = f"/v1/projects/{world.project['id']}/members/leaver"
    assert db_client.put(url, json={"roles": ["project_admin"]}, headers=world.owner).status_code == 200
    assert db_client.get(f"/v1/projects/{world.project['id']}", headers=headers).status_code == 200
    assert db_client.delete(url, headers=world.owner).status_code == 204
    r = _call(db_client, method, path, world, headers)  # same token, still unexpired
    record_rbac(f"{method} {path}", "removed member, same token", "404", str(r.status_code))
    assert r.status_code == 404


ADMIN_ROUTES = [
    r for r in REVOCATION_ROUTES if policy.PROJECT_PERMISSIONS[ROUTE_RULES[r][1]] == policy.Kind.ADMIN
]


@pytest.mark.parametrize(("method", "path"), ADMIN_ROUTES, ids=[f"{m} {p}" for m, p in ADMIN_ROUTES])
def test_downgraded_admin_loses_admin_routes_with_unexpired_token(db_client, tokens, world, method, path):
    headers = bearer(tokens.mint(tenant_id=world.tenant, user_id="demoted", roles=[]))
    db_client.get("/v1/me", headers=headers)
    url = f"/v1/projects/{world.project['id']}/members/demoted"
    db_client.put(url, json={"roles": ["project_admin"]}, headers=world.owner)
    db_client.put(url, json={"roles": ["viewer"]}, headers=world.owner)
    r = _call(db_client, method, path, world, headers)
    record_rbac(
        f"{method} {path}", "project_admin downgraded to viewer, same token", "403", str(r.status_code)
    )
    assert r.status_code == 403
    assert db_client.get(f"/v1/projects/{world.project['id']}", headers=headers).status_code == 200


def test_re_added_member_regains_access(db_client, tokens, world):
    headers = bearer(tokens.mint(tenant_id=world.tenant, user_id="returner", roles=[]))
    db_client.get("/v1/me", headers=headers)
    url = f"/v1/projects/{world.project['id']}/members/returner"
    project = f"/v1/projects/{world.project['id']}"
    db_client.put(url, json={"roles": ["developer"]}, headers=world.owner)
    db_client.delete(url, headers=world.owner)
    assert db_client.get(project, headers=headers).status_code == 404
    db_client.put(url, json={"roles": ["developer"]}, headers=world.owner)
    assert db_client.get(project, headers=headers).status_code == 200
    record_rbac(
        f"GET {project.replace(world.project['id'], '{project_id}')}", "re-added member", "200", "200"
    )


# ---------------------------------------------------------------- cross-tenant membership attacks (AC 5, 8)


def test_cannot_grant_a_foreign_user_access(db_client, tokens, world, owner_engine):
    other = uuid.uuid4()
    foreigner = bearer(tokens.mint(tenant_id=other, user_id="foreigner", roles=["tenant_admin"]))
    db_client.get("/v1/me", headers=foreigner)  # foreigner exists in tenant B's directory
    url = f"/v1/projects/{world.project['id']}/members/foreigner"
    # 1) tenant A admin tries to add tenant B's user
    r = db_client.put(url, json={"roles": ["project_admin"]}, headers=world.owner)
    record_rbac(
        "PUT /v1/projects/{project_id}/members/{user_id}",
        "add other tenant's user",
        "404",
        str(r.status_code),
    )
    assert r.status_code == 404 and r.json()["code"] == "USER_NOT_IN_TENANT"
    # 2) tenant B admin tries to add themselves to tenant A's project
    r = db_client.put(url, json={"roles": ["project_admin"]}, headers=foreigner)
    record_rbac(
        "PUT /v1/projects/{project_id}/members/{user_id}",
        "other tenant adds itself",
        "404",
        str(r.status_code),
    )
    assert r.status_code == 404 and r.json()["code"] == "NOT_FOUND"
    # 3) the foreigner still sees nothing
    assert db_client.get(f"/v1/projects/{world.project['id']}", headers=foreigner).status_code == 404
    with owner_engine.connect() as conn:
        rows = conn.execute(text("SELECT count(*) FROM project_members WHERE user_id='foreigner'")).scalar()
    assert rows == 0


def test_other_tenant_cannot_remove_or_read_members(db_client, tokens, world, owner_engine):
    attacker = bearer(tokens.mint(tenant_id=uuid.uuid4(), user_id="attacker", roles=["tenant_admin"]))
    base = f"/v1/projects/{world.project['id']}/members"
    assert db_client.get(base, headers=attacker).status_code == 404
    assert db_client.delete(f"{base}/owner", headers=attacker).status_code == 404
    with owner_engine.connect() as conn:
        members = (
            conn.execute(
                text("SELECT user_id FROM project_members WHERE project_id=:p ORDER BY user_id"),
                {"p": world.project["id"]},
            )
            .scalars()
            .all()
        )
    assert members == ["owner", "target"]


def test_directory_never_lists_other_tenants_users(db_client, tokens, world):
    stranger = bearer(tokens.mint(tenant_id=uuid.uuid4(), user_id="stranger", roles=[]))
    db_client.get("/v1/me", headers=stranger)
    users = db_client.get("/v1/users?limit=100", headers=stranger).json()["items"]
    assert [u["user_id"] for u in users] == ["stranger"]
    record_rbac("GET /v1/users", "other tenant lists directory", "own users only", "own users only")
