"""SQLAlchemy Core table definitions. Migrations are hand-written in migrations/versions; keep both in sync.

Every tenant-scoped table carries tenant_id and is protected by FORCE ROW LEVEL SECURITY (see 0001 migration).
"""

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Computed,
    Date,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    PrimaryKeyConstraint,
    SmallInteger,
    Table,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR, UUID
from sqlalchemy.types import UserDefinedType

metadata = MetaData()

APP_ROLE = "inproom_app"

TENANT_SCOPED_TABLES = (
    "tenants",
    "workspaces",
    "projects",
    "project_members",
    "project_settings_versions",
    "audit_events",
    "outbox_events",
    "idempotency_keys",
    "tenant_users",
    "source_connections",
    "connection_secrets",
    "project_repositories",
    "webhook_deliveries",
    "project_jira_sources",
    "jira_schema_snapshots",
    "project_confluence_sources",
    "confluence_pages",
    "confluence_page_versions",
    "sync_jobs",
    "source_sync_state",
    "migration_plans",
    "migration_runs",
    "migration_issues",
    "source_objects",
    "source_revisions",
    "derivatives",
    "code_snapshots",
    "code_symbols",
    "source_policies",
    "knowledge_heads",
    "knowledge_changes",
    "knowledge_chunks",
    "chunk_embeddings",
    "chunk_embedding_failures",
    "graph_nodes",
    "graph_edges",
    "graph_sources",
    "graph_reviews",
    "memory_snapshots",
    "memory_snapshot_entries",
    "model_calls",
    "model_attempts",
    "model_budgets",
    "model_usage_tenant",
    "model_usage_project",
    "model_keys",
    "model_key_grants",
    "process_definitions",
    "tenant_model_defaults",
    "process_instances",
    "process_steps",
    "process_evidence",
    "process_proposals",
    "process_votes",
    "process_effects",
)

# Project roles allowed in project_members (mirrors app.authz.policy.PROJECT_ROLES; checked by a unit test).
PROJECT_ROLE_VALUES = (
    "project_admin",
    "product_owner",
    "tech_lead",
    "developer",
    "reviewer",
    "qa_lead",
    "tester",
    "release_manager",
    "viewer",
)


class Vector(UserDefinedType):
    """pgvector's `vector` (INPROOM-204). Untyped in the table (dimensions vary by model); `Vector(n)` is used
    in casts so the query matches the per-model HNSW index expression. Values are bound as text."""

    cache_ok = True

    def __init__(self, dimensions: int | None = None):
        self.dimensions = dimensions

    def get_col_spec(self, **kw) -> str:
        return f"vector({int(self.dimensions)})" if self.dimensions else "vector"


def _id() -> Column:
    return Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()"))


def _created() -> Column:
    return Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now())


tenants = Table(
    "tenants",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("name", Text, nullable=False),
    Column("residency_region", Text, nullable=False, server_default="default"),
    Column("status", Text, nullable=False, server_default="ACTIVE"),
    _created(),
    CheckConstraint("status IN ('ACTIVE','SUSPENDED')", name="ck_tenants_status"),
)

workspaces = Table(
    "workspaces",
    metadata,
    _id(),
    Column("tenant_id", UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False),
    Column("slug", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("created_by", Text, nullable=False),
    _created(),
    UniqueConstraint("tenant_id", "slug", name="uq_workspaces_tenant_slug"),
    UniqueConstraint("tenant_id", "id", name="uq_workspaces_tenant_id"),
    CheckConstraint("slug ~ '^[a-z][a-z0-9-]{1,39}$'", name="ck_workspaces_slug"),
)

projects = Table(
    "projects",
    metadata,
    _id(),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("workspace_id", UUID(as_uuid=True), nullable=False),
    Column("key", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("description", Text),
    Column("mode", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("owner_id", Text, nullable=False),
    Column("settings_version", Integer, nullable=False, server_default="1"),
    Column("version", Integer, nullable=False, server_default="1"),
    _created(),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    ForeignKeyConstraint(
        ["tenant_id", "workspace_id"], ["workspaces.tenant_id", "workspaces.id"], name="fk_projects_workspace"
    ),
    UniqueConstraint("tenant_id", "key", name="uq_projects_tenant_key"),
    UniqueConstraint("tenant_id", "id", name="uq_projects_tenant_id"),
    CheckConstraint("key ~ '^[A-Z][A-Z0-9]{1,9}$'", name="ck_projects_key"),
    CheckConstraint("mode IN ('NEW','MIGRATION')", name="ck_projects_mode"),
    CheckConstraint("status IN ('ACTIVE','PENDING_SOURCES','ARCHIVED')", name="ck_projects_status"),
    CheckConstraint("char_length(name) BETWEEN 3 AND 120", name="ck_projects_name"),
)

project_members = Table(
    "project_members",
    metadata,
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("user_id", Text, nullable=False),
    Column("role", Text, nullable=False),
    Column("added_by", Text, nullable=False),
    Column("added_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("project_id", "user_id", "role", name="pk_project_members"),
    CheckConstraint(
        "role IN (" + ",".join(f"'{r}'" for r in PROJECT_ROLE_VALUES) + ")", name="ck_project_members_role"
    ),
    ForeignKeyConstraint(
        ["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"], name="fk_members_project"
    ),
)

project_settings_versions = Table(
    "project_settings_versions",
    metadata,
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("version", Integer, nullable=False),
    Column("settings", JSONB, nullable=False),
    Column("content_sha256", Text, nullable=False),
    Column("created_by", Text, nullable=False),
    _created(),
    # INPROOM-102: schema of the stored document (1 = legacy, read as v2), note and changed paths per version.
    Column("schema_version", SmallInteger, nullable=False, server_default="1"),
    Column("change_note", Text),
    Column("changed_paths", ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")),
    PrimaryKeyConstraint("project_id", "version", name="pk_project_settings_versions"),
    CheckConstraint("version >= 1", name="ck_settings_version_positive"),
    ForeignKeyConstraint(
        ["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"], name="fk_settings_project"
    ),
)

audit_events = Table(
    "audit_events",
    metadata,
    _id(),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True)),
    Column("actor_id", Text, nullable=False),
    Column("action", Text, nullable=False),
    Column("target_type", Text, nullable=False),
    Column("target_id", Text),
    Column("outcome", Text, nullable=False),
    Column("reason", Text),
    Column("payload_sha256", Text),
    Column("trace_id", Text),
    Column("occurred_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("outcome IN ('SUCCESS','DENIED','FAILED')", name="ck_audit_outcome"),
)

outbox_events = Table(
    "outbox_events",
    metadata,
    _id(),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("type", Text, nullable=False),
    Column("payload", JSONB, nullable=False),
    _created(),
    Column("published_at", DateTime(timezone=True)),
)

idempotency_keys = Table(
    "idempotency_keys",
    metadata,
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("key", Text, nullable=False),
    Column("request_sha256", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("response_status", SmallInteger),
    Column("response_body", JSONB),
    _created(),
    PrimaryKeyConstraint("tenant_id", "key", name="pk_idempotency_keys"),
    CheckConstraint("status IN ('IN_PROGRESS','COMPLETED')", name="ck_idempotency_status"),
    CheckConstraint("char_length(key) BETWEEN 1 AND 128", name="ck_idempotency_key_len"),
)

# Tenant user directory (INPROOM-20): users are registered on GET /v1/me; members can only be added from here.
tenant_users = Table(
    "tenant_users",
    metadata,
    Column("tenant_id", UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False),
    Column("user_id", Text, nullable=False),
    Column("email", Text),
    Column("display_name", Text),
    Column("first_seen_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("last_seen_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("tenant_id", "user_id", name="pk_tenant_users"),
)

# ---------------------------------------------------------------- source connectors (INPROOM-108)

source_connections = Table(
    "source_connections",
    metadata,
    _id(),
    Column("tenant_id", UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False),
    Column("provider", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("display_name", Text, nullable=False),
    Column("base_url", Text, nullable=False),
    Column("auth_type", Text, nullable=False),
    Column("account_login", Text),
    Column("granted_scopes", ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")),
    Column("credential_fingerprint", Text),
    Column("status", Text, nullable=False),
    Column("health", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("last_checked_at", DateTime(timezone=True)),
    Column("created_by", Text, nullable=False),
    _created(),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("version", Integer, nullable=False, server_default="1"),
    UniqueConstraint("tenant_id", "id", name="uq_source_connections_tenant_id"),
    UniqueConstraint("tenant_id", "display_name", name="uq_source_connections_name"),
    CheckConstraint("provider IN ('github','jira','confluence')", name="ck_source_connections_provider"),
    CheckConstraint("kind IN ('git','jira','confluence')", name="ck_source_connections_kind"),
    CheckConstraint(
        "auth_type IN ('token','github_app','basic_token','pat')", name="ck_source_connections_auth"
    ),
    CheckConstraint(
        "status IN ('ACTIVE','DEGRADED','INVALID','REVOKED')", name="ck_source_connections_status"
    ),
)

connection_secrets = Table(
    "connection_secrets",
    metadata,
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("connection_id", UUID(as_uuid=True), nullable=False),
    Column("purpose", Text, nullable=False),
    Column("key_id", Text, nullable=False),
    Column("nonce", LargeBinary, nullable=False),
    Column("ciphertext", LargeBinary, nullable=False),
    # Null in both: encrypted directly with an environment key, before envelopes (INPROOM-239).
    Column("kms_provider", Text),
    Column("wrapped_key", Text),
    _created(),
    PrimaryKeyConstraint("connection_id", "purpose", name="pk_connection_secrets"),
    ForeignKeyConstraint(
        ["tenant_id", "connection_id"],
        ["source_connections.tenant_id", "source_connections.id"],
        name="fk_secrets_connection",
    ),
    CheckConstraint("purpose IN ('credential','webhook')", name="ck_connection_secrets_purpose"),
    CheckConstraint("(kms_provider IS NULL) = (wrapped_key IS NULL)", name="ck_connection_secrets_envelope"),
)

project_repositories = Table(
    "project_repositories",
    metadata,
    _id(),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("connection_id", UUID(as_uuid=True), nullable=False),
    Column("provider_repo_id", Text, nullable=False),
    Column("full_name", Text, nullable=False),
    Column("private", Boolean, nullable=False),
    Column("default_branch", Text, nullable=False),
    Column("branches", ARRAY(Text), nullable=False),
    Column("permissions", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("status", Text, nullable=False),
    Column("status_reason", Text),
    Column("pause_cause", Text),
    Column("excluded_by", Text),
    Column("excluded_at", DateTime(timezone=True)),
    Column("webhook_id", Text),
    Column("webhook_status", Text, nullable=False, server_default="none"),
    Column("selected_by", Text, nullable=False),
    Column("selected_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("version", Integer, nullable=False, server_default="1"),
    UniqueConstraint("project_id", "connection_id", "provider_repo_id", name="uq_project_repositories_repo"),
    ForeignKeyConstraint(
        ["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"], name="fk_project_repos_project"
    ),
    ForeignKeyConstraint(
        ["tenant_id", "connection_id"],
        ["source_connections.tenant_id", "source_connections.id"],
        name="fk_project_repos_connection",
    ),
    CheckConstraint("status IN ('ACTIVE','PAUSED')", name="ck_project_repositories_status"),
    CheckConstraint(
        "webhook_status IN ('none','registered','failed','not_configured')",
        name="ck_project_repositories_webhook",
    ),
    CheckConstraint("cardinality(branches) BETWEEN 1 AND 50", name="ck_project_repositories_branches"),
    CheckConstraint(
        "pause_cause IN ('access','connection_revoked','excluded')",
        name="ck_project_repositories_pause_cause",
    ),
)

webhook_deliveries = Table(
    "webhook_deliveries",
    metadata,
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("connection_id", UUID(as_uuid=True), nullable=False),
    Column("delivery_id", Text, nullable=False),
    Column("event", Text, nullable=False),
    Column("provider_repo_id", Text),
    Column("outcome", Text, nullable=False),
    Column("received_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("connection_id", "delivery_id", name="pk_webhook_deliveries"),
    ForeignKeyConstraint(
        ["tenant_id", "connection_id"],
        ["source_connections.tenant_id", "source_connections.id"],
        name="fk_deliveries_connection",
    ),
    CheckConstraint("outcome IN ('processed','ignored')", name="ck_webhook_deliveries_outcome"),
)


project_jira_sources = Table(
    "project_jira_sources",
    metadata,
    _id(),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("connection_id", UUID(as_uuid=True), nullable=False),
    Column("jira_project_id", Text, nullable=False),
    Column("jira_key", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("status_reason", Text),
    Column("pause_cause", Text),
    Column("excluded_by", Text),
    Column("excluded_at", DateTime(timezone=True)),
    Column("capabilities", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("mapping", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("mapping_version", Integer, nullable=False, server_default="1"),
    Column("snapshot_version", Integer, nullable=False, server_default="0"),
    Column("warnings", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    # INPROOM-188: issues under a Jira security level are withheld unless allowed here
    Column(
        "security",
        JSONB,
        nullable=False,
        server_default=text("""'{"include_secured": false, "allowed_levels": []}'::jsonb"""),
    ),
    Column("selected_by", Text, nullable=False),
    Column("selected_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("version", Integer, nullable=False, server_default="1"),
    UniqueConstraint("tenant_id", "id", name="uq_project_jira_sources_tenant_id"),
    UniqueConstraint(
        "project_id", "connection_id", "jira_project_id", name="uq_project_jira_sources_project"
    ),
    ForeignKeyConstraint(
        ["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"], name="fk_jira_sources_project"
    ),
    ForeignKeyConstraint(
        ["tenant_id", "connection_id"],
        ["source_connections.tenant_id", "source_connections.id"],
        name="fk_jira_sources_connection",
    ),
    CheckConstraint("status IN ('ACTIVE','PAUSED')", name="ck_project_jira_sources_status"),
    CheckConstraint(
        "pause_cause IN ('access','connection_revoked','excluded')",
        name="ck_project_jira_sources_pause_cause",
    ),
)

jira_schema_snapshots = Table(
    "jira_schema_snapshots",
    metadata,
    _id(),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("source_id", UUID(as_uuid=True), nullable=False),
    Column("version", Integer, nullable=False),
    Column("fingerprint", Text, nullable=False),
    Column("schema", JSONB, nullable=False),
    Column("diff", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("discovered_by", Text, nullable=False),
    Column("discovered_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("source_id", "version", name="uq_jira_schema_snapshots_version"),
    ForeignKeyConstraint(
        ["tenant_id", "source_id"],
        ["project_jira_sources.tenant_id", "project_jira_sources.id"],
        name="fk_jira_snapshots_source",
        ondelete="CASCADE",
    ),
    CheckConstraint("version >= 1", name="ck_jira_schema_snapshots_version"),
)

project_confluence_sources = Table(
    "project_confluence_sources",
    metadata,
    _id(),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("connection_id", UUID(as_uuid=True), nullable=False),
    Column("space_id", Text, nullable=False),
    Column("space_key", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("filters", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("capabilities", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("status", Text, nullable=False),
    Column("status_reason", Text),
    Column("pause_cause", Text),
    Column("excluded_by", Text),
    Column("excluded_at", DateTime(timezone=True)),
    Column("warnings", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("last_synced_at", DateTime(timezone=True)),
    Column("last_sync", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("selected_by", Text, nullable=False),
    Column("selected_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("version", Integer, nullable=False, server_default="1"),
    UniqueConstraint("tenant_id", "id", name="uq_project_confluence_sources_tenant_id"),
    UniqueConstraint("project_id", "connection_id", "space_id", name="uq_project_confluence_sources_space"),
    ForeignKeyConstraint(
        ["tenant_id", "project_id"],
        ["projects.tenant_id", "projects.id"],
        name="fk_confluence_sources_project",
    ),
    ForeignKeyConstraint(
        ["tenant_id", "connection_id"],
        ["source_connections.tenant_id", "source_connections.id"],
        name="fk_confluence_sources_connection",
    ),
    CheckConstraint("status IN ('ACTIVE','PAUSED')", name="ck_project_confluence_sources_status"),
    CheckConstraint(
        "pause_cause IN ('access','connection_revoked','excluded')",
        name="ck_project_confluence_sources_pause_cause",
    ),
)

confluence_pages = Table(
    "confluence_pages",
    metadata,
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("source_id", UUID(as_uuid=True), nullable=False),
    Column("page_id", Text, nullable=False),
    Column("title", Text, nullable=False),
    Column("parent_page_id", Text),
    Column("ancestors", ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")),
    Column("status", Text, nullable=False),
    Column("status_reason", Text),
    Column("current_version", Integer, nullable=False),
    Column("content_sha256", Text, nullable=False),
    Column("labels", ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")),
    Column("restrictions", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("attachments", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("author", Text),
    Column("last_modified_at", Text),
    Column("web_url", Text),
    Column("first_seen_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("source_id", "page_id", name="pk_confluence_pages"),
    ForeignKeyConstraint(
        ["tenant_id", "source_id"],
        ["project_confluence_sources.tenant_id", "project_confluence_sources.id"],
        name="fk_confluence_pages_source",
        ondelete="CASCADE",
    ),
    CheckConstraint(
        "status IN ('CURRENT','RESTRICTED','EXCLUDED','DELETED')", name="ck_confluence_pages_status"
    ),
)

confluence_page_versions = Table(
    "confluence_page_versions",
    metadata,
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("source_id", UUID(as_uuid=True), nullable=False),
    Column("page_id", Text, nullable=False),
    Column("version", Integer, nullable=False),
    Column("content_sha256", Text, nullable=False),
    Column("title", Text, nullable=False),
    Column("author", Text),
    Column("created_at", Text),
    Column("message", Text),
    Column("seen_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("source_id", "page_id", "version", name="pk_confluence_page_versions"),
    ForeignKeyConstraint(
        ["tenant_id", "source_id"],
        ["project_confluence_sources.tenant_id", "project_confluence_sources.id"],
        name="fk_confluence_versions_source",
        ondelete="CASCADE",
    ),
)

sync_jobs = Table(
    "sync_jobs",
    metadata,
    _id(),
    Column("tenant_id", UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False),
    Column("project_id", UUID(as_uuid=True)),
    Column("source_kind", Text, nullable=False),
    Column("source_id", UUID(as_uuid=True), nullable=False),
    Column("reason", Text, nullable=False),
    Column("mode", Text, nullable=False, server_default="incremental"),
    Column("status", Text, nullable=False, server_default="QUEUED"),
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("triggers", Integer, nullable=False, server_default="1"),
    Column("hints", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("run_after", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("locked_by", Text),
    Column("locked_until", DateTime(timezone=True)),
    Column("last_error", JSONB),
    Column("result", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("started_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
    CheckConstraint(
        "source_kind IN ('git','jira','confluence','connection','migration','derive','purge','sweep','code',"
        "'embed', 'graph', 'process', 'audit_purge', 'requirements', 'breakdown', 'breakdown_publish',"
        "'breakdown_links', 'readiness')",
        name="ck_sync_jobs_kind",
    ),
    CheckConstraint("reason IN ('webhook','schedule','manual','recovery')", name="ck_sync_jobs_reason"),
    CheckConstraint("mode IN ('incremental','full')", name="ck_sync_jobs_mode"),
    CheckConstraint(
        "status IN ('QUEUED','RUNNING','SUCCEEDED','FAILED','DEAD','SKIPPED')", name="ck_sync_jobs_status"
    ),
)

source_sync_state = Table(
    "source_sync_state",
    metadata,
    Column("tenant_id", UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False),
    Column("project_id", UUID(as_uuid=True)),
    Column("source_kind", Text, nullable=False),
    Column("source_id", UUID(as_uuid=True), nullable=False),
    Column("watermark", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("last_success_at", DateTime(timezone=True)),
    Column("last_attempt_at", DateTime(timezone=True)),
    Column("last_full_at", DateTime(timezone=True)),
    Column("next_due_at", DateTime(timezone=True)),
    Column("consecutive_failures", Integer, nullable=False, server_default="0"),
    Column("last_error", JSONB),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("source_kind", "source_id", name="pk_source_sync_state"),
    CheckConstraint(
        "source_kind IN ('git','jira','confluence','connection','migration','derive','purge','sweep','code',"
        "'embed', 'graph', 'process', 'audit_purge', 'requirements', 'breakdown', 'breakdown_publish',"
        "'breakdown_links', 'readiness')",
        name="ck_source_sync_state_kind",
    ),
)

migration_plans = Table(
    "migration_plans",
    metadata,
    _id(),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("jira_source_id", UUID(as_uuid=True), nullable=False),
    Column("import_mode", Text, nullable=False, server_default="jira_authoritative"),
    Column("history_since", Date),
    Column("status", Text, nullable=False, server_default="DRAFT"),
    Column("baseline", JSONB),
    Column("created_by", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("version", Integer, nullable=False, server_default="1"),
    UniqueConstraint("project_id", name="uq_migration_plans_project"),
    UniqueConstraint("tenant_id", "id", name="uq_migration_plans_tenant_id"),
    ForeignKeyConstraint(
        ["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"], name="fk_migration_plans_project"
    ),
    ForeignKeyConstraint(
        ["tenant_id", "jira_source_id"],
        ["project_jira_sources.tenant_id", "project_jira_sources.id"],
        name="fk_migration_plans_jira_source",
    ),
    CheckConstraint("import_mode IN ('jira_authoritative')", name="ck_migration_plans_mode"),
    CheckConstraint("status IN ('DRAFT','SCANNED','BASELINED')", name="ck_migration_plans_status"),
)

migration_runs = Table(
    "migration_runs",
    metadata,
    _id(),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("plan_id", UUID(as_uuid=True), nullable=False),
    Column("plan_version", Integer, nullable=False, server_default="0"),
    Column("status", Text, nullable=False, server_default="QUEUED"),
    Column("cursor", Text),
    Column("pages_done", Integer, nullable=False, server_default="0"),
    Column("issues_seen", Integer, nullable=False, server_default="0"),
    Column("counts", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("diagnostics", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("scanned_as", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("error", JSONB),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("started_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
    UniqueConstraint("tenant_id", "id", name="uq_migration_runs_tenant_id"),
    ForeignKeyConstraint(
        ["tenant_id", "plan_id"],
        ["migration_plans.tenant_id", "migration_plans.id"],
        name="fk_migration_runs_plan",
    ),
    CheckConstraint("status IN ('QUEUED','RUNNING','SUCCEEDED','FAILED')", name="ck_migration_runs_status"),
)

migration_issues = Table(
    "migration_issues",
    metadata,
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("jira_issue_id", Text, nullable=False),
    Column("key", Text, nullable=False),
    Column("original_key", Text, nullable=False),
    Column("type_raw", Text, nullable=False),
    Column("type", Text, nullable=False),
    Column("status_raw", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("parent_issue_id", Text),
    Column("parent_key", Text),
    Column("summary", Text, nullable=False),
    Column("creator", Text),
    Column("reporter", Text),
    Column("created_at", Text),
    Column("updated_at", Text),
    Column("links", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("flags", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("present", Boolean, nullable=False, server_default=text("true")),
    Column("first_seen_run", UUID(as_uuid=True), nullable=False),
    Column("last_seen_run", UUID(as_uuid=True), nullable=False),
    Column("baseline_snapshot", JSONB),
    Column("security_level", Text),  # INPROOM-315: the issue's Jira security level, if any
    PrimaryKeyConstraint("project_id", "jira_issue_id", name="pk_migration_issues"),
    ForeignKeyConstraint(
        ["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"], name="fk_migration_issues_project"
    ),
)

source_objects = Table(
    "source_objects",
    metadata,
    _id(),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("source_kind", Text, nullable=False),
    Column("source_id", UUID(as_uuid=True), nullable=False),
    Column("external_id", Text, nullable=False),
    Column("parent_external_id", Text),
    Column("verified_ref", Text),
    Column("title", Text, nullable=False, server_default=""),
    Column("uri", Text),
    Column("status", Text, nullable=False, server_default="CURRENT"),
    Column("status_reason", Text),
    Column("acl", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("current_revision_id", UUID(as_uuid=True)),
    Column("revisions", Integer, nullable=False, server_default="0"),
    Column("first_seen_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("last_seen_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("deleted_at", DateTime(timezone=True)),
    UniqueConstraint(
        "project_id", "source_kind", "source_id", "external_id", name="uq_source_objects_identity"
    ),
    UniqueConstraint("tenant_id", "id", name="uq_source_objects_tenant_id"),
    ForeignKeyConstraint(
        ["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"], name="fk_source_objects_project"
    ),
    CheckConstraint("source_kind IN ('confluence','jira','git','upload')", name="ck_source_objects_kind"),
    CheckConstraint(
        "status IN ('CURRENT','RESTRICTED','EXCLUDED','DELETED','TOO_LARGE')", name="ck_source_objects_status"
    ),
)

source_revisions = Table(
    "source_revisions",
    metadata,
    _id(),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("object_id", UUID(as_uuid=True), nullable=False),
    Column("seq", Integer, nullable=False),
    Column("parent_revision_id", UUID(as_uuid=True)),
    Column("provider_version", Text),
    Column("provider_meta", JSONB),  # INPROOM-210: this revision's provider facts (author, time, commit)
    Column("content_sha256", Text, nullable=False),
    Column("size_bytes", BigInteger, nullable=False),
    Column("media_type", Text, nullable=False),
    Column("blob_key", Text),
    Column("acl", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("job_id", UUID(as_uuid=True)),
    Column("fetched_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("purged_at", DateTime(timezone=True)),
    UniqueConstraint("object_id", "seq", name="uq_source_revisions_seq"),
    UniqueConstraint("tenant_id", "id", name="uq_source_revisions_tenant_id"),
    ForeignKeyConstraint(
        ["tenant_id", "object_id"],
        ["source_objects.tenant_id", "source_objects.id"],
        name="fk_source_revisions_object",
        ondelete="CASCADE",
    ),
    CheckConstraint("seq >= 1", name="ck_source_revisions_seq"),
)

derivatives = Table(
    "derivatives",
    metadata,
    _id(),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("revision_id", UUID(as_uuid=True), nullable=False),
    Column("kind", Text, nullable=False),
    Column("producer", Text, nullable=False),
    Column("producer_version", Integer, nullable=False),
    Column("status", Text, nullable=False, server_default="PENDING"),
    Column("output_sha256", Text),
    Column("size_bytes", BigInteger),
    Column("blob_key", Text),
    Column("error", JSONB),
    Column("reason", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("built_at", DateTime(timezone=True)),
    Column("invalidated_at", DateTime(timezone=True)),
    Column("purged_at", DateTime(timezone=True)),
    ForeignKeyConstraint(
        ["tenant_id", "revision_id"],
        ["source_revisions.tenant_id", "source_revisions.id"],
        name="fk_derivatives_revision",
        ondelete="CASCADE",
    ),
    CheckConstraint(
        "status IN ('PENDING','READY','FAILED','SUPERSEDED','INVALIDATED')", name="ck_derivatives_status"
    ),
)

code_snapshots = Table(
    "code_snapshots",
    metadata,
    _id(),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("source_id", UUID(as_uuid=True), nullable=False),
    Column("branch", Text, nullable=False),
    Column("commit_sha", Text, nullable=False),
    Column("status", Text, nullable=False, server_default="RUNNING"),
    Column("truncated", Boolean, nullable=False, server_default=text("false")),
    Column("counts", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("skipped", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("renames", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("skipped_blobs", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("codeowners", JSONB),
    Column("started_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("finished_at", DateTime(timezone=True)),
    UniqueConstraint("source_id", "branch", "commit_sha", name="uq_code_snapshots_commit"),
    UniqueConstraint("tenant_id", "id", name="uq_code_snapshots_tenant_id"),
    ForeignKeyConstraint(
        ["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"], name="fk_code_snapshots_project"
    ),
    CheckConstraint("status IN ('RUNNING','COMPLETE','PARTIAL','RETIRED')", name="ck_code_snapshots_status"),
)

code_symbols = Table(
    "code_symbols",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("derivative_id", UUID(as_uuid=True), nullable=False),
    Column("revision_id", UUID(as_uuid=True), nullable=False),
    Column("object_id", UUID(as_uuid=True), nullable=False),
    Column("source_id", UUID(as_uuid=True), nullable=False),
    Column("branch", Text, nullable=False),
    Column("path", Text, nullable=False),
    Column("blob_sha", Text, nullable=False),
    Column("commit_sha", Text, nullable=False, server_default=""),
    Column("language", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("container", Text),
    Column("signature", Text),
    Column("line_start", Integer, nullable=False),
    Column("line_end", Integer, nullable=False),
    ForeignKeyConstraint(
        ["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"], name="fk_code_symbols_project"
    ),
)

source_policies = Table(
    "source_policies",
    metadata,
    _id(),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("source_kind", Text, nullable=False),
    Column("source_id", UUID(as_uuid=True), nullable=False),
    Column("trust", Text, nullable=False),
    Column("classification", Text, nullable=False),
    Column("reason", Text, nullable=False),
    Column("updated_by", Text, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("version", Integer, nullable=False, server_default="1"),
    UniqueConstraint("source_kind", "source_id", name="uq_source_policies_source"),
    ForeignKeyConstraint(
        ["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"], name="fk_source_policies_project"
    ),
    CheckConstraint("source_kind IN ('confluence','jira','git','upload')", name="ck_source_policies_kind"),
    CheckConstraint(
        "trust IN ('authoritative','trusted','reference','untrusted')", name="ck_source_policies_trust"
    ),
    CheckConstraint(
        "classification IN ('public','internal','confidential')", name="ck_source_policies_classification"
    ),
)

# INPROOM-186: the per-project knowledge change feed (written by knowledge_append(); see migration 0020).
knowledge_heads = Table(
    "knowledge_heads",
    metadata,
    Column("project_id", UUID(as_uuid=True), primary_key=True),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("seq", BigInteger, nullable=False, server_default="0"),
    Column("txid", BigInteger),
    ForeignKeyConstraint(
        ["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"], name="fk_knowledge_heads_project"
    ),
)

knowledge_changes = Table(
    "knowledge_changes",
    metadata,
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("seq", BigInteger, nullable=False),
    Column("at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("change", Text, nullable=False),
    Column("scope", Text, nullable=False),
    Column("source_kind", Text, nullable=False),
    Column("source_id", UUID(as_uuid=True), nullable=False),
    Column("external_id", Text),
    Column("branch", Text),
    Column("reason", Text, nullable=False),
    Column("revision_seq", Integer),
    PrimaryKeyConstraint("project_id", "seq", name="pk_knowledge_changes"),
    ForeignKeyConstraint(
        ["tenant_id", "project_id"],
        ["projects.tenant_id", "projects.id"],
        name="fk_knowledge_changes_project",
    ),
    CheckConstraint("change IN ('invalidated','restored','refreshed')", name="ck_knowledge_changes_change"),
    CheckConstraint("scope IN ('item','source')", name="ck_knowledge_changes_scope"),
    CheckConstraint(
        "(scope = 'item') = (external_id IS NOT NULL)", name="ck_knowledge_changes_item_has_external_id"
    ),
)

# INPROOM-203: the queryable projection of READY chunks@1 derivatives (see migration 0022).
knowledge_chunks = Table(
    "knowledge_chunks",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("derivative_id", UUID(as_uuid=True), nullable=False),
    Column("revision_id", UUID(as_uuid=True), nullable=False),
    Column("object_id", UUID(as_uuid=True), nullable=False),
    Column("source_kind", Text, nullable=False),
    Column("source_id", UUID(as_uuid=True), nullable=False),
    Column("external_id", Text, nullable=False),
    Column("seq", Integer, nullable=False),
    Column("ordinal", Integer, nullable=False),
    Column("anchor", Text),
    Column("path", ARRAY(Text), nullable=False, server_default="{}"),
    Column("page", Integer),
    Column("line_start", Integer),
    Column("line_end", Integer),
    Column("context", Text, nullable=False, server_default=""),
    Column("text", Text, nullable=False),
    Column("tokens", Integer, nullable=False),
    Column("sha256", Text, nullable=False),
    Column("title", Text, nullable=False, server_default=""),  # the item's title when projected (INPROOM-211)
    # INPROOM-211: the lexical index (stemmed + verbatim; external id and context weighted A, text B).
    # INPROOM-359: an upload's id is its random UUID, which Postgres splits into stray words: left out.
    Column(
        "search_tsv",
        TSVECTOR,
        Computed(
            "setweight(to_tsvector('simple'::regconfig, title || ' ' || "
            "CASE WHEN source_kind = 'upload' THEN '' ELSE external_id END || ' ' || context), 'A')"
            " || "
            "setweight(to_tsvector('english'::regconfig, title || ' ' || context), 'A') || "
            "setweight(to_tsvector('english'::regconfig, text), 'B') || "
            "setweight(to_tsvector('simple'::regconfig, text), 'B')",
            persisted=True,
        ),
    ),
    UniqueConstraint("derivative_id", "ordinal", name="uq_knowledge_chunks_ordinal"),
    ForeignKeyConstraint(
        ["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"], name="fk_knowledge_chunks_project"
    ),
)
Index("ix_knowledge_chunks_revision", knowledge_chunks.c.project_id, knowledge_chunks.c.revision_id)
Index("ix_knowledge_chunks_sha", knowledge_chunks.c.tenant_id, knowledge_chunks.c.sha256)
Index("ix_knowledge_chunks_tsv", knowledge_chunks.c.search_tsv, postgresql_using="gin")

# INPROOM-204: one vector per (tenant, model, chunk sha256), and chunks a model permanently rejected.
chunk_embeddings = Table(
    "chunk_embeddings",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("model", Text, nullable=False),
    Column("model_version", Text, nullable=False),
    Column("dimensions", Integer, nullable=False),
    Column("sha256", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("embedding", Vector(), nullable=False),
    Column("key_id", UUID(as_uuid=True)),  # the project's own key that made it, if any (INPROOM-267)
    Column("key_version", Integer),
    UniqueConstraint("tenant_id", "model", "sha256", name="uq_chunk_embeddings_key"),
    CheckConstraint("(key_id IS NULL) = (key_version IS NULL)", name="ck_chunk_embeddings_key"),
)

chunk_embedding_failures = Table(
    "chunk_embedding_failures",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("model", Text, nullable=False),
    Column("sha256", Text, nullable=False),
    Column("code", Text, nullable=False),
    Column("detail", Text, nullable=False),
    Column("attempts", Integer, nullable=False, server_default="1"),
    Column("last_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("project_id", "model", "sha256", name="uq_chunk_embedding_failures_key"),
    ForeignKeyConstraint(
        ["tenant_id", "project_id"],
        ["projects.tenant_id", "projects.id"],
        name="fk_chunk_embedding_failures_project",
    ),
)

# INPROOM-215: the knowledge graph (a projection of the content store; reviews are the only durable data).


def _graph_fk(name: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"], name=f"fk_{name}_project"
    )


graph_nodes = Table(
    "graph_nodes",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("key", Text, nullable=False),  # natural key, e.g. jira:PAY-17
    Column("type", Text, nullable=False),
    Column("label", Text, nullable=False, server_default=""),
    Column("role", Text, nullable=False),  # item: the item's own node; derived: an entity the item names
    Column("attributes", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("object_id", UUID(as_uuid=True), nullable=False),
    Column("revision_id", UUID(as_uuid=True), nullable=False),
    UniqueConstraint("project_id", "key", "object_id", name="uq_graph_nodes_occurrence"),
    CheckConstraint("role IN ('item','derived')", name="ck_graph_nodes_role"),
    _graph_fk("graph_nodes"),
)
Index("ix_graph_nodes_object", graph_nodes.c.object_id)

graph_edges = Table(
    "graph_edges",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("from_key", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("to_key", Text, nullable=False),
    Column("origin", Text, nullable=False),  # validated (a source field) | inferred (read from text)
    Column("confidence", Float, nullable=False),
    Column("extractor", Text, nullable=False),
    Column("evidence", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("object_id", UUID(as_uuid=True), nullable=False),  # the item whose extraction produced it
    Column("revision_id", UUID(as_uuid=True), nullable=False),
    UniqueConstraint("project_id", "object_id", "from_key", "kind", "to_key", name="uq_graph_edges_key"),
    CheckConstraint("origin IN ('validated','inferred')", name="ck_graph_edges_origin"),
    _graph_fk("graph_edges"),
)
Index("ix_graph_edges_from", graph_edges.c.project_id, graph_edges.c.from_key)
Index("ix_graph_edges_to", graph_edges.c.project_id, graph_edges.c.to_key)
Index("ix_graph_edges_object", graph_edges.c.object_id)

graph_sources = Table(
    "graph_sources",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("object_id", UUID(as_uuid=True), nullable=False),
    Column("revision_id", UUID(as_uuid=True), nullable=False),
    Column("extractor", Text, nullable=False),
    Column("extracted_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("object_id", name="uq_graph_sources_object"),
    _graph_fk("graph_sources"),
)

graph_reviews = Table(
    "graph_reviews",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("from_key", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("to_key", Text, nullable=False),
    Column("action", Text, nullable=False),  # confirm | reject | manual
    Column("reason", Text, nullable=False),
    Column("actor", Text, nullable=False),
    Column("at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("project_id", "from_key", "kind", "to_key", name="uq_graph_reviews_edge"),
    CheckConstraint("action IN ('confirm','reject','manual')", name="ck_graph_reviews_action"),
    _graph_fk("graph_reviews"),
)

# INPROOM-224: Markdown project memory snapshots (a projection; entries name the item each line cites).
memory_snapshots = Table(
    "memory_snapshots",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("version", Integer, nullable=False),
    Column("feed_head", BigInteger, nullable=False),
    Column("generator", Text, nullable=False),
    Column("sha256", Text, nullable=False),
    Column("counts", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("redactions", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("metadata", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("reason", Text, nullable=False),
    Column("created_by", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("project_id", "version", name="uq_memory_snapshots_version"),
    ForeignKeyConstraint(
        ["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"], name="fk_memory_snapshots_project"
    ),
)

memory_snapshot_entries = Table(
    "memory_snapshot_entries",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("snapshot_id", BigInteger, nullable=False),
    Column("section", Text, nullable=False),
    Column("ordinal", Integer, nullable=False),
    Column("line", Text, nullable=False),
    Column("citation", JSONB),
    Column("object_id", UUID(as_uuid=True)),  # null: header and section lines
    Column("revision_id", UUID(as_uuid=True)),
    Column(
        "depends_on", ARRAY(UUID(as_uuid=True)), nullable=False, server_default="{}"
    ),  # every item it names
    UniqueConstraint("snapshot_id", "ordinal", name="uq_memory_snapshot_entries_ordinal"),
    ForeignKeyConstraint(
        ["snapshot_id"],
        ["memory_snapshots.id"],
        name="fk_memory_snapshot_entries_snapshot",
        ondelete="CASCADE",
    ),
)
Index("ix_memory_snapshot_entries_object", memory_snapshot_entries.c.object_id)
Index("ix_memory_snapshot_entries_depends_on", memory_snapshot_entries.c.depends_on, postgresql_using="gin")

# One row per attempt of a model call (INPROOM-236): metadata and hashes, never text. Append-only.
model_calls = Table(
    "model_calls",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("call_id", UUID(as_uuid=True), nullable=False),
    Column("attempt", Integer, nullable=False),
    Column("task", Text, nullable=False),
    Column("prompt_version", Text, nullable=False),
    Column("model_name", Text, nullable=False),
    Column("adapter", Text, nullable=False),
    Column("location", Text, nullable=False),
    Column("model_requested", Text, nullable=False),
    Column("model_reported", Text),
    Column("provider_request_id", Text),
    Column("outcome", Text, nullable=False),
    Column("finish_reason", Text),
    Column("input_tokens", Integer),
    Column("cached_input_tokens", Integer),
    Column("output_tokens", Integer),
    Column("reasoning_tokens", Integer),
    Column("latency_ms", Integer, nullable=False),
    Column("input_sha256", Text, nullable=False),
    Column("output_sha256", Text),
    Column("citations", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("actor", Text, nullable=False),
    Column("trace_id", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("region", Text),  # the model's label at the time (INPROOM-250)
    Column("key_id", UUID(as_uuid=True)),  # the customer key used, if any (INPROOM-241)
    Column("key_version", Integer),
    Column("prompt_sha256", Text),  # what the attempt ran under (INPROOM-255); null: recorded before it
    Column("route_version", Text),
    Column("settings_version", Integer),
    Column("defaults_version", Integer),
    Column("reserved_tokens", BigInteger),  # INPROOM-256; null: recorded before it
    Column("charged_tokens", BigInteger),  # counted against the budgets: what was used, or the reservation
    Column("budget_version", Integer),
    CheckConstraint("(key_id IS NULL) = (key_version IS NULL)", name="ck_model_calls_key"),
    ForeignKeyConstraint(
        ["tenant_id", "key_id"], ["model_keys.tenant_id", "model_keys.id"], name="fk_model_calls_key"
    ),
    UniqueConstraint("call_id", "attempt", name="uq_model_calls_attempt"),
    ForeignKeyConstraint(
        ["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"], name="fk_model_calls_project"
    ),
)
Index("ix_model_calls_project", model_calls.c.project_id, model_calls.c.id)

# Written before an attempt is sent (INPROOM-255): an attempt whose process died is still on record.
model_attempts = Table(
    "model_attempts",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("call_id", UUID(as_uuid=True), nullable=False),
    Column("attempt", Integer, nullable=False),
    Column("task", Text, nullable=False),
    Column("model_name", Text, nullable=False),
    Column("prompt_sha256", Text, nullable=False),
    Column("route_version", Text, nullable=False),
    Column("settings_version", Integer, nullable=False),
    Column("defaults_version", Integer, nullable=False),
    Column("actor", Text, nullable=False),
    Column("trace_id", Text),
    Column("started_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("reserved_tokens", BigInteger, nullable=False, server_default="0"),  # INPROOM-256
    Column("budget_version", Integer, nullable=False, server_default="0"),
    UniqueConstraint("call_id", "attempt", name="uq_model_attempts_attempt"),
    ForeignKeyConstraint(
        ["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"], name="fk_model_attempts_project"
    ),
)
Index("ix_model_attempts_project", model_attempts.c.project_id, model_attempts.c.id)

# Token budgets (INPROOM-256): the tenant's monthly ceiling; usage per calendar month (UTC).
model_budgets = Table(
    "model_budgets",
    metadata,
    Column("tenant_id", UUID(as_uuid=True), ForeignKey("tenants.id"), primary_key=True),
    Column("monthly_tokens", BigInteger),  # null: unlimited
    Column("version", Integer, nullable=False),
    Column("updated_by", Text, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("monthly_tokens > 0", name="ck_model_budgets_positive"),
)
model_usage_tenant = Table(
    "model_usage_tenant",
    metadata,
    Column("tenant_id", UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False),
    Column("month", Date, nullable=False),
    Column("used", BigInteger, nullable=False, server_default="0"),
    Column("reserved", BigInteger, nullable=False, server_default="0"),
    PrimaryKeyConstraint("tenant_id", "month", name="pk_model_usage_tenant"),
)
model_usage_project = Table(
    "model_usage_project",
    metadata,
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("month", Date, nullable=False),
    Column("used", BigInteger, nullable=False, server_default="0"),
    Column("reserved", BigInteger, nullable=False, server_default="0"),
    PrimaryKeyConstraint("project_id", "month", name="pk_model_usage_project"),
    ForeignKeyConstraint(
        ["tenant_id", "project_id"],
        ["projects.tenant_id", "projects.id"],
        name="fk_model_usage_project_project",
    ),
)

Index("ix_audit_events_tenant_time", audit_events.c.tenant_id, audit_events.c.occurred_at)
Index("ix_outbox_unpublished", outbox_events.c.created_at, postgresql_where=text("published_at IS NULL"))
Index("ix_idempotency_created", idempotency_keys.c.created_at)
Index("ix_tenant_users_email", tenant_users.c.tenant_id, tenant_users.c.email)
Index(
    "uq_sync_jobs_queued",
    sync_jobs.c.source_kind,
    sync_jobs.c.source_id,
    unique=True,
    postgresql_where=text("status = 'QUEUED'"),
)
Index("ix_sync_jobs_due", sync_jobs.c.status, sync_jobs.c.run_after)
Index("ix_sync_jobs_project", sync_jobs.c.tenant_id, sync_jobs.c.project_id, sync_jobs.c.created_at)
Index(
    "ix_migration_runs_project",
    migration_runs.c.tenant_id,
    migration_runs.c.project_id,
    migration_runs.c.created_at,
)
Index("ix_migration_issues_parent", migration_issues.c.project_id, migration_issues.c.parent_issue_id)
Index(
    "ix_source_objects_source",
    source_objects.c.tenant_id,
    source_objects.c.project_id,
    source_objects.c.source_kind,
    source_objects.c.source_id,
)
Index("ix_source_revisions_sha", source_revisions.c.tenant_id, source_revisions.c.content_sha256)
Index(
    "uq_derivatives_live",
    derivatives.c.revision_id,
    derivatives.c.kind,
    derivatives.c.producer,
    derivatives.c.producer_version,
    unique=True,
    postgresql_where=text("status IN ('PENDING','READY','FAILED')"),
)
Index(
    "ix_derivatives_project_status", derivatives.c.tenant_id, derivatives.c.project_id, derivatives.c.status
)
Index("ix_derivatives_sha", derivatives.c.tenant_id, derivatives.c.output_sha256)
Index(
    "ix_source_objects_parent",
    source_objects.c.project_id,
    source_objects.c.source_kind,
    source_objects.c.source_id,
    source_objects.c.parent_external_id,
    postgresql_where=text("parent_external_id IS NOT NULL"),
)
Index(
    "ix_derivatives_producer_status",
    derivatives.c.tenant_id,
    derivatives.c.project_id,
    derivatives.c.producer,
    derivatives.c.status,
)
Index(
    "ix_code_snapshots_branch",
    code_snapshots.c.tenant_id,
    code_snapshots.c.source_id,
    code_snapshots.c.branch,
    code_snapshots.c.started_at,
)
Index(
    "ix_code_symbols_name",
    code_symbols.c.tenant_id,
    code_symbols.c.project_id,
    func.lower(code_symbols.c.name),
)
Index("ix_code_symbols_derivative", code_symbols.c.derivative_id)

# ---------------------------------------------------------------- customer model keys (INPROOM-240)

model_keys = Table(
    "model_keys",
    metadata,
    _id(),
    Column("tenant_id", UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False),
    Column("name", Text, nullable=False),
    Column("adapter", Text, nullable=False),
    Column("base_url", Text, nullable=False),
    Column("origin", Text, nullable=False),  # the only place the key may be sent; bound into its encryption
    Column("version", Integer, nullable=False, server_default="1"),  # of the secret
    Column("status", Text, nullable=False),
    Column("verified", Boolean, nullable=False),
    Column("key_hash", Text, nullable=False),
    Column("kms_provider", Text),  # null, like the next four, once revoked
    Column("key_id", Text),
    Column("wrapped_key", Text),
    Column("nonce", LargeBinary),
    Column("ciphertext", LargeBinary),
    Column("last_used_at", DateTime(timezone=True)),
    Column("last_rejected_at", DateTime(timezone=True)),
    Column("created_by", Text, nullable=False),
    _created(),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("tenant_id", "id", name="uq_model_keys_tenant_id"),
    UniqueConstraint("tenant_id", "name", name="uq_model_keys_name"),
    CheckConstraint("status IN ('ACTIVE','REVOKED')", name="ck_model_keys_status"),
    CheckConstraint(
        "num_nonnulls(kms_provider, key_id, wrapped_key, nonce, ciphertext) = "
        "CASE status WHEN 'ACTIVE' THEN 5 ELSE 0 END",
        name="ck_model_keys_secret",
    ),
)

model_key_grants = Table(
    "model_key_grants",
    metadata,
    Column("tenant_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("model_name", Text, nullable=False),
    Column("key_id", UUID(as_uuid=True), nullable=False),
    Column("granted_by", Text, nullable=False),
    _created(),
    PrimaryKeyConstraint("project_id", "model_name", name="pk_model_key_grants"),
    ForeignKeyConstraint(
        ["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"], name="fk_model_key_grants_project"
    ),
    ForeignKeyConstraint(
        ["tenant_id", "key_id"], ["model_keys.tenant_id", "model_keys.id"], name="fk_model_key_grants_key"
    ),
    Index("ix_model_key_grants_key", "key_id"),
)

# ---------------------------------------------------------------- tenant model defaults (INPROOM-250)

tenant_model_defaults = Table(
    "tenant_model_defaults",
    metadata,
    Column("tenant_id", UUID(as_uuid=True), ForeignKey("tenants.id"), primary_key=True),
    Column("policy", Text, nullable=False),
    Column("regions", ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")),
    Column("version", Integer, nullable=False),
    Column("updated_by", Text, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("policy IN ('cloud_allowed','local_only')", name="ck_tenant_model_defaults_policy"),
)

# ---------------------------------------------------------------- model capacity (INPROOM-251)
# Deployment-wide, no tenant data. The application reaches them only through functions (0033, 0034).

model_slots = Table(
    "model_slots",
    metadata,
    Column("lease", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("model", Text, nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Index("ix_model_slots_model", "model"),
)

model_health = Table(
    "model_health",
    metadata,
    Column("model", Text, primary_key=True),
    Column("failures", Integer, nullable=False, server_default="0"),
    Column("down_until", DateTime(timezone=True)),
    Column("probe", UUID(as_uuid=True)),  # lease of the recovery probe (INPROOM-254)
)


process_definitions = Table(  # INPROOM-274: tenant process versions, immutable
    "process_definitions",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("tenant_id", UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False),
    Column("key", Text, nullable=False),
    Column("version", Integer, nullable=False),
    Column("name", Text, nullable=False),
    Column("source", Text, nullable=False),
    Column("format", Text, nullable=False),
    Column("definition", JSONB, nullable=False),
    Column("sha256", Text, nullable=False),
    Column("published_by", Text, nullable=False),
    Column("published_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("tenant_id", "key", "version", name="uq_process_definitions_version"),
    CheckConstraint("version >= 1", name="ck_process_definitions_version"),
    CheckConstraint("format IN ('yaml','json')", name="ck_process_definitions_format"),
)


def _tenant_fk() -> Column:
    return Column("tenant_id", UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)


def _instance_fk() -> Column:
    return Column("instance_id", UUID(as_uuid=True), ForeignKey("process_instances.id"), nullable=False)


def _now(name: str = "at") -> Column:
    return Column(name, DateTime(timezone=True), nullable=False, server_default=func.now())


process_instances = Table(  # INPROOM-279: a running (or finished) process; it moves only through the engine
    "process_instances",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    _tenant_fk(),
    Column("project_id", UUID(as_uuid=True), ForeignKey("projects.id"), nullable=False),
    Column("process_key", Text, nullable=False),
    Column("process_version", Integer, nullable=False),
    Column("title", Text, nullable=False),
    Column("inputs", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("stage", Text, nullable=False),
    Column("entry", Integer, nullable=False, server_default="1"),  # the current stage entry, +1 per move
    Column("status", Text, nullable=False, server_default="active"),
    Column("attempt", Integer, nullable=False, server_default="1"),
    Column("proposer", Text),  # who ended the previous stage: they may not approve this one
    Column("hold", JSONB),  # {code, message, by} while held
    Column("due_at", DateTime(timezone=True)),  # the current stage's timeout
    Column("started_by", Text, nullable=False),
    _now("created_at"),
    _now("updated_at"),
    Column("finished_at", DateTime(timezone=True)),
    # INPROOM-280: the starter's tenant roles; agent steps run as the starter without a token
    Column("starter_roles", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    CheckConstraint(
        "status IN ('active','held','completed','failed','cancelled')", name="ck_process_instances_status"
    ),
    CheckConstraint("entry >= 1 AND attempt >= 1", name="ck_process_instances_counts"),
)
Index(
    "ix_process_instances_project",
    process_instances.c.project_id,
    process_instances.c.status,
    process_instances.c.created_at,
)
Index(
    "ix_process_instances_due",
    process_instances.c.due_at,
    postgresql_where=text("status = 'active' AND due_at IS NOT NULL"),
)

process_steps = Table(  # INPROOM-279: the journal, insert and read only
    "process_steps",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    _tenant_fk(),
    _instance_fk(),
    Column("kind", Text, nullable=False),
    Column("entry", Integer, nullable=False),
    Column("from_stage", Text),
    Column("to_stage", Text, nullable=False),
    Column("outcome", Text),
    Column("status", Text, nullable=False),
    Column("attempt", Integer, nullable=False),
    Column("actor", Text, nullable=False),
    Column("system", Boolean, nullable=False, server_default=text("false")),
    Column("evidence", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("detail", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    _now(),
    CheckConstraint(
        "kind IN ('start','move','hold','resume','cancel','settle','migrate')", name="ck_process_steps_kind"
    ),
)
Index("ix_process_steps_instance", process_steps.c.instance_id, process_steps.c.id)

process_evidence = Table(  # INPROOM-279: evidence attached to a stage entry
    "process_evidence",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    _tenant_fk(),
    _instance_fk(),
    Column("entry", Integer, nullable=False),
    Column("kind", Text, nullable=False),
    Column("ref", Text, nullable=False),
    Column("added_by", Text, nullable=False),
    _now(),
    UniqueConstraint("instance_id", "entry", "kind", "ref", name="uq_process_evidence"),
)

process_proposals = Table(  # INPROOM-285: what an approval stage approves; immutable versions
    "process_proposals",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    _tenant_fk(),
    _instance_fk(),
    Column("entry", Integer, nullable=False),
    Column("stage", Text, nullable=False),
    Column("process_version", Integer, nullable=False),  # INPROOM-291: its policy is this version's
    Column("version", Integer, nullable=False),
    Column("summary", Text, nullable=False),
    Column("body", JSONB, nullable=False),
    Column("target", JSONB),
    Column(
        "sources", JSONB, nullable=False, server_default=text("'[]'::jsonb")
    ),  # [{object_id, revision_id}]
    Column("sha256", Text, nullable=False),
    Column("proposer", Text, nullable=False),
    _now(),
    UniqueConstraint("instance_id", "entry", "version", name="uq_process_proposals_version"),
    CheckConstraint("version >= 1", name="ck_process_proposals_version"),
    CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_process_proposals_sha256"),
)
Index(
    "ix_process_proposals_instance",
    process_proposals.c.instance_id,
    process_proposals.c.entry,
    process_proposals.c.version,
)

process_votes = Table(  # INPROOM-279; since INPROOM-286 one vote per person per proposal version
    "process_votes",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    _tenant_fk(),
    _instance_fk(),
    Column("entry", Integer, nullable=False),
    Column("stage", Text, nullable=False),
    Column("voter", Text, nullable=False),
    Column("decision", Text, nullable=False),
    Column("comment", Text),
    _now(),
    Column("proposal_id", UUID(as_uuid=True), ForeignKey("process_proposals.id")),  # NULL: before INPROOM-43
    Column("proposal_sha256", Text),
    Column("voter_roles", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("expires_at", DateTime(timezone=True)),
    CheckConstraint("decision IN ('approve','reject')", name="ck_process_votes_decision"),
)
Index("ix_process_votes_proposal_voter", process_votes.c.proposal_id, process_votes.c.voter)

process_effects = Table(  # INPROOM-280: the effect ledger, recorded before any external action is sent
    "process_effects",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    _tenant_fk(),
    _instance_fk(),
    Column("key", Text, nullable=False),
    Column("entry", Integer, nullable=False),
    Column("attempt", Integer, nullable=False),
    Column("action", Text, nullable=False),
    Column("repeatable", Boolean, nullable=False),
    Column("status", Text, nullable=False, server_default="started"),
    Column("sends", Integer, nullable=False, server_default="1"),
    Column("request_sha256", Text, nullable=False),
    Column("result", JSONB),
    Column("error", JSONB),
    _now("created_at"),
    Column("finished_at", DateTime(timezone=True)),
    # INPROOM-293: a tool write is keyed by its approved proposal and the tool
    Column("proposal_id", UUID(as_uuid=True), ForeignKey("process_proposals.id")),
    Column("tool", Text),
    Column("sent_at", DateTime(timezone=True)),
    UniqueConstraint("tenant_id", "key", name="uq_process_effects_key"),
    CheckConstraint(
        "status IN ('started','succeeded','failed','unknown','settled','not_sent')",
        name="ck_process_effects_status",
    ),
)


evidence_records = Table(  # INPROOM-299: append-only, hash-chained evidence of each external mutation
    "evidence_records",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    _tenant_fk(),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("chain", Text, nullable=False),  # the mutation's key, e.g. write:<proposal id>:<tool>
    Column("instance_id", UUID(as_uuid=True), nullable=False),  # no FK: evidence outlives instances
    Column("seq", Integer, nullable=False),
    Column("kind", Text, nullable=False),
    Column("actor", JSONB, nullable=False),
    Column("payload", JSONB, nullable=False),
    Column("prev_sha256", Text, nullable=False),
    Column("sha256", Text, nullable=False),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("tenant_id", "chain", "seq", name="uq_evidence_records_seq"),
    CheckConstraint("seq >= 1", name="ck_evidence_records_seq"),
    CheckConstraint(
        "kind IN ('proposal','approval','sent','result','settled')", name="ck_evidence_records_kind"
    ),
    CheckConstraint("prev_sha256 ~ '^[0-9a-f]{64}$'", name="ck_evidence_records_prev"),
    CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_evidence_records_sha256"),
)
Index(
    "ix_evidence_records_project",
    evidence_records.c.tenant_id,
    evidence_records.c.project_id,
    evidence_records.c.recorded_at,
)
Index("ix_evidence_records_instance", evidence_records.c.tenant_id, evidence_records.c.instance_id)


# ---------------------------------------------------------------- audit retention (INPROOM-301)
tenant_audit_settings = Table(  # no row: the default of 7 years
    "tenant_audit_settings",
    metadata,
    Column("tenant_id", UUID(as_uuid=True), ForeignKey("tenants.id"), primary_key=True),
    Column("retention_years", Integer, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_by", Text, nullable=False),
    CheckConstraint("retention_years BETWEEN 1 AND 10", name="ck_tenant_audit_settings_years"),
)


# ------------------------------------------------------- requirement intake (INPROOM-305, INPROOM-46)
REQUIREMENT_KINDS = "'functional','non_functional','constraint','assumption'"
FINDING_KINDS = (
    "'ambiguity','conflict','duplicate','missing_constraint','open_question','missing_acceptance_criteria',"
    "'vague_wording','insufficient_detail','low_confidence','parse_failed','source_inaccessible','uncited'"
)
ANALYSIS_ACTIVE = "status IN ('queued','waiting','running')"


def _draft_fk() -> Column:
    return Column("draft_id", UUID(as_uuid=True), ForeignKey("requirement_drafts.id"), nullable=False)


requirement_drafts = Table(  # one requirement draft of a project: typed text and linked documents
    "requirement_drafts",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    _tenant_fk(),
    Column("project_id", UUID(as_uuid=True), ForeignKey("projects.id"), nullable=False),
    Column("title", Text, nullable=False),
    Column("text", Text, nullable=False, server_default=text("''")),
    Column("status", Text, nullable=False, server_default=text("'draft'")),
    Column("version", Integer, nullable=False, server_default=text("1")),  # If-Match
    Column("revision", Integer, nullable=False, server_default=text("1")),  # the current revision's n
    Column("created_by", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_by", Text, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("status IN ('draft','analyzed','approved')", name="ck_requirement_drafts_status"),
    CheckConstraint("char_length(title) BETWEEN 1 AND 300", name="ck_requirement_drafts_title"),
    CheckConstraint("char_length(text) <= 50000", name="ck_requirement_drafts_text"),
)
Index(
    "ix_requirement_drafts_project",
    requirement_drafts.c.tenant_id,
    requirement_drafts.c.project_id,
    requirement_drafts.c.updated_at,
)

requirement_revisions = Table(  # insert-only: every save, with each document pinned to its revision
    "requirement_revisions",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    _tenant_fk(),
    _draft_fk(),
    Column("n", Integer, nullable=False),
    Column("title", Text, nullable=False),
    Column("text", Text, nullable=False),
    Column("documents", JSONB, nullable=False),  # [{document_id, seq, sha256, filename, media_type}]
    Column("sha256", Text, nullable=False),
    Column("created_by", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("draft_id", "n", name="uq_requirement_revisions_n"),
    CheckConstraint("n >= 1", name="ck_requirement_revisions_n"),
    CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_requirement_revisions_sha256"),
)

requirement_draft_documents = Table(  # which project documents a draft uses; unlinking keeps the document
    "requirement_draft_documents",
    metadata,
    _tenant_fk(),
    Column(
        "draft_id", UUID(as_uuid=True), ForeignKey("requirement_drafts.id"), primary_key=True, nullable=False
    ),
    Column("document_id", Text, primary_key=True, nullable=False),  # the upload's external_id
    Column("added_by", Text, nullable=False),
    Column("added_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("removed_at", DateTime(timezone=True)),
)

requirement_analyses = Table(  # one analysis of one exact draft revision (a `requirements` job)
    "requirement_analyses",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    _tenant_fk(),
    Column("project_id", UUID(as_uuid=True), ForeignKey("projects.id"), nullable=False),
    _draft_fk(),
    Column("revision", Integer, nullable=False),
    Column("status", Text, nullable=False, server_default=text("'queued'")),
    Column("error", JSONB),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    Column("requested_by", Text, nullable=False),
    Column("requester_roles", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("call_id", UUID(as_uuid=True)),
    Column("task", Text, nullable=False),
    Column("prompt_version", Text, nullable=False),
    Column("model", Text),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("started_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
    CheckConstraint(
        "status IN ('queued','waiting','running','succeeded','failed')", name="ck_requirement_analyses_status"
    ),
)
Index(
    "uq_requirement_analyses_active",
    requirement_analyses.c.draft_id,
    requirement_analyses.c.revision,
    unique=True,
    postgresql_where=text(ANALYSIS_ACTIVE),
)
Index("ix_requirement_analyses_draft", requirement_analyses.c.tenant_id, requirement_analyses.c.draft_id)

extracted_requirements = Table(  # what an analysis understood, each item cited; reviewed in place
    "extracted_requirements",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    _tenant_fk(),
    Column("analysis_id", UUID(as_uuid=True), ForeignKey("requirement_analyses.id"), nullable=False),
    _draft_fk(),
    Column("n", Integer, nullable=False),
    Column("kind", Text, nullable=False),
    Column("text", Text, nullable=False),
    Column("original_text", Text, nullable=False),
    Column("confidence", Text, nullable=False),
    Column("source", Text, nullable=False),
    Column("anchors", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("review", Text, nullable=False, server_default=text("'proposed'")),
    Column("reviewed_by", Text),
    Column("reviewed_at", DateTime(timezone=True)),
    Column("version", Integer, nullable=False, server_default=text("1")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("analysis_id", "n", name="uq_extracted_requirements_n"),
    CheckConstraint(f"kind IN ({REQUIREMENT_KINDS})", name="ck_extracted_requirements_kind"),
    CheckConstraint("confidence IN ('high','medium','low')", name="ck_extracted_requirements_confidence"),
    CheckConstraint("source IN ('model','user')", name="ck_extracted_requirements_source"),
    CheckConstraint(
        "review IN ('proposed','confirmed','edited','rejected')", name="ck_extracted_requirements_review"
    ),
    CheckConstraint("char_length(text) BETWEEN 1 AND 4000", name="ck_extracted_requirements_text"),
)

requirement_findings = Table(  # ambiguities, conflicts, gaps and failures an analysis found
    "requirement_findings",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    _tenant_fk(),
    Column("analysis_id", UUID(as_uuid=True), ForeignKey("requirement_analyses.id"), nullable=False),
    _draft_fk(),
    Column("n", Integer, nullable=False),
    Column("kind", Text, nullable=False),
    Column("detail", Text, nullable=False),
    Column("anchors", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("requirements", JSONB, nullable=False, server_default=text("'[]'::jsonb")),  # related item n
    Column("resolved", Boolean, nullable=False, server_default=text("false")),
    Column("resolution", Text),
    Column("resolved_by", Text),
    Column("resolved_at", DateTime(timezone=True)),
    Column("version", Integer, nullable=False, server_default=text("1")),
    UniqueConstraint("analysis_id", "n", name="uq_requirement_findings_n"),
    CheckConstraint(f"kind IN ({FINDING_KINDS})", name="ck_requirement_findings_kind"),
)

requirement_notes = Table(  # insert-only: standalone notes on a draft
    "requirement_notes",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    _tenant_fk(),
    _draft_fk(),
    Column("text", Text, nullable=False),
    Column("author", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("char_length(text) BETWEEN 1 AND 10000", name="ck_requirement_notes_text"),
)

requirement_baselines = Table(  # insert-only: an approved, cited requirements baseline (feeds E07)
    "requirement_baselines",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    _tenant_fk(),
    Column("project_id", UUID(as_uuid=True), ForeignKey("projects.id"), nullable=False),
    _draft_fk(),
    Column("revision", Integer, nullable=False),
    Column("analysis_id", UUID(as_uuid=True), ForeignKey("requirement_analyses.id"), nullable=False),
    Column("requirements", JSONB, nullable=False),
    Column("open_questions", JSONB, nullable=False),
    Column("sha256", Text, nullable=False),
    Column("approved_by", Text, nullable=False),
    Column("approved_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("draft_id", "revision", name="uq_requirement_baselines_revision"),
    CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_requirement_baselines_sha256"),
)


# ------------------------------------------------ AI epic and story breakdown (INPROOM-313, INPROOM-47)
BREAKDOWN_RUN_ACTIVE = "status IN ('queued','running')"


def _tree_fk() -> Column:
    return Column("tree_id", UUID(as_uuid=True), ForeignKey("breakdown_trees.id"), nullable=False)


def _jsonb(name: str, default: str) -> Column:
    return Column(name, JSONB, nullable=False, server_default=text(f"'{default}'::jsonb"))


breakdown_trees = Table(  # one draft tree per project
    "breakdown_trees",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    _tenant_fk(),
    Column("project_id", UUID(as_uuid=True), ForeignKey("projects.id"), nullable=False, unique=True),
    Column(  # the target; removing the source leaves the tree without one
        "jira_source_id", UUID(as_uuid=True), ForeignKey("project_jira_sources.id", ondelete="SET NULL")
    ),
    Column("schema_version", Integer),  # the target's schema snapshot the nodes were validated against
    Column("version", Integer, nullable=False, server_default=text("1")),  # If-Match
    Column("created_by", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_by", Text, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

breakdown_nodes = Table(  # Epics, Stories and Subtasks of a draft tree
    "breakdown_nodes",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    _tenant_fk(),
    Column("project_id", UUID(as_uuid=True), ForeignKey("projects.id"), nullable=False),
    _tree_fk(),
    Column("parent_id", UUID(as_uuid=True), ForeignKey("breakdown_nodes.id")),
    Column("kind", Text, nullable=False),
    Column("ref", Text, nullable=False),  # deterministic; survives regeneration; INPROOM-49 maps it to a key
    Column("position", Integer, nullable=False, server_default=text("0")),
    Column("origin", Text, nullable=False),
    Column("title", Text, nullable=False),
    _jsonb("fields", "{}"),  # the work item contract, without the title
    _jsonb("field_origins", "{}"),  # {field: "user" | "ai"}; a human field is never replaced silently
    Column("original_description", Text, nullable=False, server_default=text("''")),  # never changed
    _jsonb("source_refs", "[]"),  # [{baseline_id, requirement_n}]
    Column("model", JSONB),  # {task, prompt_version, model, call_id} of the accepted AI content
    Column("match", JSONB),  # MIGRATION: {classification, jira_key, issue_updated_at, reasons, decision, ...}
    Column("jira_key", Text),  # an existing Jira issue this node reuses or updates
    # INPROOM-331: the issue it was published as (never jira_key: that would change the approved payload)
    Column("published_key", Text),
    Column("published_at", DateTime(timezone=True)),
    Column("published_run_id", UUID(as_uuid=True)),
    _jsonb("validation", "[]"),  # [{code, detail}] against the target schema
    Column("revision", Integer, nullable=False, server_default=text("1")),
    Column("version", Integer, nullable=False, server_default=text("1")),  # If-Match
    Column("created_by", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_by", Text, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    # INPROOM-344: out of the tree, and of everything computed from it; its history stays
    Column("removed_at", DateTime(timezone=True)),
    Column("removed_by", Text),
    Column("removed_reason", Text),
    Column("removal_id", UUID(as_uuid=True)),  # INPROOM-345: what one removal took out, restored together
    UniqueConstraint("tree_id", "ref", name="uq_breakdown_nodes_ref"),
    CheckConstraint("kind IN ('epic','story','subtask')", name="ck_breakdown_nodes_kind"),
    CheckConstraint("(removed_at IS NULL) = (removed_by IS NULL)", name="ck_breakdown_nodes_removed"),
    CheckConstraint("origin IN ('user','ai','imported')", name="ck_breakdown_nodes_origin"),
    CheckConstraint("char_length(title) BETWEEN 1 AND 300", name="ck_breakdown_nodes_title"),
    CheckConstraint("char_length(original_description) <= 20000", name="ck_breakdown_nodes_description"),
)
Index(
    "ix_breakdown_nodes_tree",
    breakdown_nodes.c.tenant_id,
    breakdown_nodes.c.tree_id,
    breakdown_nodes.c.parent_id,
)

breakdown_node_revisions = Table(  # insert-only: every change of a node
    "breakdown_node_revisions",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    _tenant_fk(),
    Column("node_id", UUID(as_uuid=True), ForeignKey("breakdown_nodes.id"), nullable=False),
    Column("n", Integer, nullable=False),
    Column("parent_id", UUID(as_uuid=True)),
    Column("title", Text, nullable=False),
    Column("fields", JSONB, nullable=False),
    Column("field_origins", JSONB, nullable=False),
    Column("match", JSONB),
    Column("cause", Text, nullable=False),
    Column("node_version", Integer),  # INPROOM-345: the node's version after it; null before migration 0055
    Column("position", Integer),  # among its siblings; null before migration 0055
    Column("created_by", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("node_id", "n", name="uq_breakdown_node_revisions_n"),
    CheckConstraint(
        "cause IN ('user_create','user_edit','ai_accept','match_decision','jira_taken','removed',"
        "'user_move','user_copy','restored')",
        name="ck_breakdown_node_revisions_cause",
    ),
)

breakdown_runs = Table(  # a generation run (a `breakdown` job); at most one active per tree
    "breakdown_runs",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    _tenant_fk(),
    Column("project_id", UUID(as_uuid=True), ForeignKey("projects.id"), nullable=False),
    _tree_fk(),
    Column("action", Text, nullable=False),
    Column("node_id", UUID(as_uuid=True), ForeignKey("breakdown_nodes.id")),
    Column("baseline_id", UUID(as_uuid=True), ForeignKey("requirement_baselines.id")),
    _jsonb("options", "{}"),
    Column("status", Text, nullable=False, server_default=text("'queued'")),
    _jsonb("steps", "[]"),  # [{key, state}] in order; a restarted worker resumes at the first undone
    _jsonb("progress", "{}"),
    Column("error", JSONB),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    _jsonb("calls", "[]"),  # [{step, call_id, task, prompt_version, model}]
    Column("requested_by", Text, nullable=False),
    _jsonb("requester_roles", "[]"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("started_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
    CheckConstraint(
        "action IN ('generate','expand','regenerate','suggest_missing','match')",
        name="ck_breakdown_runs_action",
    ),
    CheckConstraint("status IN ('queued','running','succeeded','failed')", name="ck_breakdown_runs_status"),
)
Index(
    "uq_breakdown_runs_active",
    breakdown_runs.c.tree_id,
    unique=True,
    postgresql_where=text(BREAKDOWN_RUN_ACTIVE),
)
Index(
    "ix_breakdown_runs_tree",
    breakdown_runs.c.tenant_id,
    breakdown_runs.c.tree_id,
    breakdown_runs.c.created_at,
)

breakdown_suggestions = Table(  # what a run proposes: child nodes and field patches, decided one by one
    "breakdown_suggestions",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    _tenant_fk(),
    Column("run_id", UUID(as_uuid=True), ForeignKey("breakdown_runs.id"), nullable=False),
    _tree_fk(),
    Column("step", Text, nullable=False),  # the run step that made it; a retried step supersedes its own
    Column("kind", Text, nullable=False),
    Column("node_id", UUID(as_uuid=True), ForeignKey("breakdown_nodes.id")),  # patch: the node; child: parent
    Column("parent_suggestion_id", UUID(as_uuid=True), ForeignKey("breakdown_suggestions.id")),
    Column("position", Integer, nullable=False, server_default=text("0")),
    Column("payload", JSONB, nullable=False),
    Column("match", JSONB),
    Column("based_on_version", Integer),  # the node version a patch was made against
    Column("state", Text, nullable=False, server_default=text("'pending'")),
    Column("decided_by", Text),
    Column("decided_at", DateTime(timezone=True)),
    Column("version", Integer, nullable=False, server_default=text("1")),  # If-Match
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("kind IN ('child','patch')", name="ck_breakdown_suggestions_kind"),
    CheckConstraint(
        "state IN ('pending','accepted','rejected','stale','superseded')",
        name="ck_breakdown_suggestions_state",
    ),
)
Index(
    "ix_breakdown_suggestions_tree",
    breakdown_suggestions.c.tenant_id,
    breakdown_suggestions.c.tree_id,
    breakdown_suggestions.c.state,
)


# INPROOM-323 / story INPROOM-48: breakdown reviews on the breakdown-review process (migration 0050)
breakdown_reviews = Table(
    "breakdown_reviews",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("tenant_id", UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False),
    Column("project_id", UUID(as_uuid=True), ForeignKey("projects.id"), nullable=False),
    Column("tree_id", UUID(as_uuid=True), ForeignKey("breakdown_trees.id"), nullable=False),
    Column(
        "instance_id", UUID(as_uuid=True), ForeignKey("process_instances.id"), nullable=False, unique=True
    ),
    Column("status", Text, nullable=False, server_default=text("'in_review'")),
    Column("submission", Integer, nullable=False, server_default=text("1")),  # 1, 2, ... per changed content
    Column("proposal_entry", Integer, nullable=False),  # the review stage entry of the last submission
    Column("proposal_version", Integer, nullable=False),  # its proposal version within that entry
    Column("submitted_by", Text, nullable=False),
    Column("version", Integer, nullable=False, server_default=text("1")),  # bumped on every change
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint(
        "status IN ('in_review','changes_requested','approved','rejected')",
        name="ck_breakdown_reviews_status",
    ),
)
Index(
    "uq_breakdown_reviews_open",
    breakdown_reviews.c.tree_id,
    unique=True,
    postgresql_where=text("status IN ('in_review','changes_requested')"),
)
Index(
    "ix_breakdown_reviews_tree",
    breakdown_reviews.c.tenant_id,
    breakdown_reviews.c.tree_id,
    breakdown_reviews.c.created_at,
)

breakdown_review_comments = Table(  # insert-only
    "breakdown_review_comments",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("tenant_id", UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False),
    Column("review_id", UUID(as_uuid=True), ForeignKey("breakdown_reviews.id"), nullable=False),
    Column("proposal_version", Integer, nullable=False),
    Column("ref", Text, nullable=False),
    Column("text", Text, nullable=False),
    Column("author", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)
Index(
    "ix_breakdown_review_comments_review",
    breakdown_review_comments.c.tenant_id,
    breakdown_review_comments.c.review_id,
)


# INPROOM-331 / story INPROOM-49: publishing an approved breakdown to Jira (migration 0051)
breakdown_publish_runs = Table(
    "breakdown_publish_runs",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("tenant_id", UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False),
    Column("project_id", UUID(as_uuid=True), ForeignKey("projects.id"), nullable=False),
    Column("review_id", UUID(as_uuid=True), ForeignKey("breakdown_reviews.id"), nullable=False),
    Column("instance_id", UUID(as_uuid=True), ForeignKey("process_instances.id"), nullable=False),
    Column("proposal_entry", Integer, nullable=False),
    Column("proposal_version", Integer, nullable=False),
    Column("proposal_sha256", Text, nullable=False),
    Column("status", Text, nullable=False, server_default=text("'running'")),
    _jsonb("skip", "[]"),  # refs the publisher left out (and, through them, their children)
    Column("error", JSONB),  # why it stopped: {code, message}
    Column("created_by", Text, nullable=False),
    _jsonb("creator_roles", "[]"),  # their tenant roles at the start; project roles are checked per item
    Column("version", Integer, nullable=False, server_default=text("1")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("finished_at", DateTime(timezone=True)),
    CheckConstraint(
        "status IN ('running','waiting','held','stopped','finished','finished_with_failures')",
        name="ck_breakdown_publish_runs_status",
    ),
)
Index(
    "uq_breakdown_publish_runs_open",
    breakdown_publish_runs.c.review_id,
    unique=True,
    postgresql_where=text("status IN ('running','waiting','held')"),
)
Index(
    "ix_breakdown_publish_runs_project",
    breakdown_publish_runs.c.tenant_id,
    breakdown_publish_runs.c.project_id,
    breakdown_publish_runs.c.created_at,
)

breakdown_publish_items = Table(
    "breakdown_publish_items",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("tenant_id", UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False),
    Column("run_id", UUID(as_uuid=True), ForeignKey("breakdown_publish_runs.id"), nullable=False),
    Column("ref", Text, nullable=False),
    Column("parent_ref", Text),
    Column("node_id", UUID(as_uuid=True)),
    Column("action", Text, nullable=False),
    Column("position", Integer, nullable=False),
    Column("state", Text, nullable=False, server_default=text("'pending'")),
    Column("jira_key", Text),
    Column("link", Text),
    Column("retry_at", DateTime(timezone=True)),
    Column("code", Text),
    Column("reason", Text),
    Column("details", JSONB),  # a conflict's live and approved values
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    Column("send_round", Integer, nullable=False, server_default=text("1")),  # a resume after a final failure
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("run_id", "ref", name="uq_breakdown_publish_items_ref"),
    CheckConstraint(
        "state IN ('pending','skipped','blocked','done','waiting','failed','held')",
        name="ck_breakdown_publish_items_state",
    ),
    CheckConstraint("action IN ('create','update','reuse')", name="ck_breakdown_publish_items_action"),
)
Index(
    "ix_breakdown_publish_items_run",
    breakdown_publish_items.c.tenant_id,
    breakdown_publish_items.c.run_id,
)


# INPROOM-339 / story INPROOM-50: published nodes and their Jira issues (migration 0052)
breakdown_links = Table(
    "breakdown_links",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("tenant_id", UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False),
    Column("project_id", UUID(as_uuid=True), ForeignKey("projects.id"), nullable=False),
    Column("node_id", UUID(as_uuid=True), ForeignKey("breakdown_nodes.id"), nullable=False),
    Column("source_id", UUID(as_uuid=True), nullable=False),  # the Jira project source it was published to
    Column("jira_key", Text, nullable=False),
    Column("issue_id", Text),  # Jira's own id: the same after a move; known from the first check
    Column("state", Text, nullable=False, server_default=text("'unchecked'")),
    _jsonb("baseline", "{}"),  # parent and type at the first check, where INPROOM did not write them
    Column("live", JSONB),  # the tracked values last read; none while missing, moved or withheld
    _jsonb("differences", "[]"),  # the tracked fields whose live value is not the published one
    Column("live_updated", Text),
    Column("live_status", Text),  # for information: never a difference
    Column("moved_to", Text),
    Column("reason", Text),
    Column("checked_at", DateTime(timezone=True)),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("node_id", name="uq_breakdown_links_node"),
    CheckConstraint(
        "state IN ('unchecked','in_sync','changed','missing','moved','withheld','unlinked')",
        name="ck_breakdown_links_state",
    ),
)
Index(
    "ix_breakdown_links_source",
    breakdown_links.c.tenant_id,
    breakdown_links.c.project_id,
    breakdown_links.c.source_id,
    breakdown_links.c.issue_id,
)

breakdown_link_decisions = Table(  # append-only: what a person decided about a difference
    "breakdown_link_decisions",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("tenant_id", UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False),
    Column("project_id", UUID(as_uuid=True), ForeignKey("projects.id"), nullable=False),
    Column("node_id", UUID(as_uuid=True), ForeignKey("breakdown_nodes.id"), nullable=False),
    Column("jira_key", Text, nullable=False),
    Column("choice", Text, nullable=False),
    Column("field", Text),  # none for an unlink
    Column("seen", JSONB),  # the Jira value they saw: the current value of the next review's update
    Column("ours", JSONB),  # take: the node's value after it; nothing to send while the node still has it
    Column("reason", Text),
    Column("created_by", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()")),
    CheckConstraint("choice IN ('take','keep','unlink')", name="ck_breakdown_link_decisions_choice"),
    CheckConstraint("(choice = 'unlink') = (field IS NULL)", name="ck_breakdown_link_decisions_field"),
)
Index(
    "ix_breakdown_link_decisions_node",
    breakdown_link_decisions.c.tenant_id,
    breakdown_link_decisions.c.node_id,
    breakdown_link_decisions.c.created_at,
)


# ---------------------------------------------------------------- sprints (INPROOM-351 / story INPROOM-51)


def _sprint_scope() -> list[Column]:
    return [
        Column("tenant_id", UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False),
        Column("project_id", UUID(as_uuid=True), ForeignKey("projects.id"), nullable=False),
        Column("source_id", UUID(as_uuid=True), nullable=False),  # the project's Jira source
    ]


def _sprint_times() -> list[Column]:
    return [
        Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
        Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    ]


jira_sprints = Table(  # the sprints of a Jira source's boards, as the last sync read them
    "jira_sprints",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    *_sprint_scope(),
    Column("sprint_id", Text, nullable=False),
    Column("board_id", Text, nullable=False),
    Column("board_name", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("state", Text, nullable=False),
    Column("goal", Text),
    Column("start_at", DateTime(timezone=True)),
    Column("end_at", DateTime(timezone=True)),
    Column("complete_at", DateTime(timezone=True)),
    Column("issue_ids", JSONB),  # this project's issues in the sprint, read for active and future sprints
    Column("outside_count", Integer),  # issues of other projects in the sprint (never their ids or keys)
    Column("issues_read_at", DateTime(timezone=True)),
    Column("deleted_at", DateTime(timezone=True)),  # gone from Jira
    *_sprint_times(),
    UniqueConstraint("source_id", "sprint_id", name="uq_jira_sprints_source_sprint"),
    CheckConstraint("state IN ('future','active','closed')", name="ck_jira_sprints_state"),
)
Index(
    "ix_jira_sprints_project", jira_sprints.c.tenant_id, jira_sprints.c.project_id, jira_sprints.c.source_id
)

jira_issue_facts = Table(  # what the sprint board needs of each synced issue; a withheld one only counts
    "jira_issue_facts",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    *_sprint_scope(),
    Column("issue_id", Text, nullable=False),
    Column("key", Text),
    Column("issue_type", Text),
    Column("parent_key", Text),
    Column("status", Text),  # Jira's own status name
    Column("category", Text),  # todo | in_progress | done, from the source's status mapping
    Column("assignee_id", Text),
    Column("assignee_name", Text),
    Column("points", Float),
    Column("team", Text),
    _jsonb("sprint_ids", "[]"),  # every sprint the issue has been in
    Column("withheld", Boolean, nullable=False, server_default=text("false")),
    Column("updated", Text),
    Column(
        "kind", Text
    ),  # INPROOM-355: canonical type from the mapping (epic, story, task, subtask, bug, other)
    _jsonb("links", "[]"),  # INPROOM-355: [{type, direction, target_id, target_key}], Jira's issue links
    *_sprint_times(),
    UniqueConstraint("source_id", "issue_id", name="uq_jira_issue_facts_source_issue"),
    CheckConstraint(
        "category IS NULL OR category IN ('todo','in_progress','done')", name="ck_jira_issue_facts_category"
    ),
    CheckConstraint(
        "NOT withheld OR (key IS NULL AND issue_type IS NULL AND parent_key IS NULL AND status IS NULL "
        "AND category IS NULL AND assignee_id IS NULL AND assignee_name IS NULL AND points IS NULL "
        "AND team IS NULL)",
        name="ck_jira_issue_facts_withheld",
    ),
    CheckConstraint(
        "NOT withheld OR (kind IS NULL AND links = '[]'::jsonb)", name="ck_jira_issue_facts_withheld_links"
    ),
)
Index(
    "ix_jira_issue_facts_project",
    jira_issue_facts.c.tenant_id,
    jira_issue_facts.c.project_id,
    jira_issue_facts.c.source_id,
)
Index("ix_jira_issue_facts_sprints", jira_issue_facts.c.sprint_ids, postgresql_using="gin")

jira_sprint_reads = Table(  # per source: the last sprint read, and when a full sync last built the facts
    "jira_sprint_reads",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    *_sprint_scope(),
    _jsonb("boards", "[]"),  # [{id, name, type}]
    Column("read_at", DateTime(timezone=True)),
    Column("error_code", Text),  # the last read failed: why (the issue sync still succeeded)
    Column("error_message", Text),
    Column("facts_full_at", DateTime(timezone=True)),
    Column("links_full_at", DateTime(timezone=True)),  # INPROOM-355: a full sync built kinds and links
    *_sprint_times(),
    UniqueConstraint("source_id", name="uq_jira_sprint_reads_source"),
)


# ---------------------------------------------------------------- readiness (INPROOM-355 / story INPROOM-52)

READINESS_ACTIVE = "status IN ('queued','running')"

readiness_runs = Table(  # one analysis of a sprint or the backlog of one Jira source (a `readiness` job)
    "readiness_runs",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    *_sprint_scope(),
    Column("scope", Text, nullable=False),  # sprint | backlog
    Column("sprint_id", UUID(as_uuid=True)),  # jira_sprints.id; NULL for the backlog
    Column("status", Text, nullable=False, server_default=text("'queued'")),
    Column("requested_by", Text, nullable=False),
    _jsonb("requester_roles", "[]"),
    Column("fingerprint", Text),  # sha256 over the pinned (issue id, revision sha256), once started
    Column("pinned", JSONB),  # [{issue_id, key, revision_id, sha256}]: the stories, fixed when the run starts
    _jsonb("counts", "{}"),
    _jsonb("model", "{}"),  # the model route used, or {"rules_only": reason}
    Column("error", JSONB),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("started_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
    CheckConstraint("scope IN ('sprint','backlog')", name="ck_readiness_runs_scope"),
    CheckConstraint("(scope = 'sprint') = (sprint_id IS NOT NULL)", name="ck_readiness_runs_sprint"),
    CheckConstraint(
        "status IN ('queued','running','succeeded','partial','failed')", name="ck_readiness_runs_status"
    ),
)
Index(
    "ix_readiness_runs_project",
    readiness_runs.c.tenant_id,
    readiness_runs.c.project_id,
    readiness_runs.c.created_at,
    readiness_runs.c.id,
)
Index(
    "ix_readiness_runs_active",
    readiness_runs.c.source_id,
    readiness_runs.c.scope,
    readiness_runs.c.sprint_id,
    postgresql_where=text(READINESS_ACTIVE),
)

readiness_results = Table(  # one story of one run, pinned to its record revision
    "readiness_results",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    *_sprint_scope(),
    Column("run_id", UUID(as_uuid=True), ForeignKey("readiness_runs.id"), nullable=False),
    Column("issue_id", Text, nullable=False),
    Column("key", Text, nullable=False),
    Column("summary", Text, nullable=False),
    Column("revision_id", UUID(as_uuid=True)),  # source_revisions.id (no FK: revisions are purged by policy)
    Column("revision_sha256", Text),
    Column("status", Text, nullable=False),  # ready | clarification | review
    _jsonb("checks", "[]"),  # [{check, outcome: passed|failed|not_checked, reason}]
    _jsonb("dependencies", "{}"),  # blockers, blocking, related, parent, cycle, hidden counts
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("run_id", "issue_id", name="uq_readiness_results_run_issue"),
    CheckConstraint("status IN ('ready','clarification','review')", name="ck_readiness_results_status"),
)
Index(
    "ix_readiness_results_issue",
    readiness_results.c.tenant_id,
    readiness_results.c.source_id,
    readiness_results.c.issue_id,
    readiness_results.c.created_at,
)

readiness_findings = Table(  # why a story is not ready; written with its result, never changed
    "readiness_findings",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    Column("tenant_id", UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False),
    Column("result_id", UUID(as_uuid=True), ForeignKey("readiness_results.id"), nullable=False),
    Column("n", Integer, nullable=False),
    Column("check", Text, nullable=False),  # criteria | description | estimate | dependencies | context
    Column("kind", Text, nullable=False),
    Column("leads_to", Text, nullable=False),  # clarification | review
    Column("detail", Text, nullable=False),
    _jsonb("citations", "[]"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("result_id", "n", name="uq_readiness_findings_result_n"),
    CheckConstraint("leads_to IN ('clarification','review')", name="ck_readiness_findings_leads_to"),
)

readiness_overrides = Table(  # a story marked ready by a product owner or admin, bound to one revision
    "readiness_overrides",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")),
    *_sprint_scope(),
    Column("issue_id", Text, nullable=False),
    Column("revision_sha256", Text, nullable=False),
    Column("reason", Text, nullable=False),
    Column("set_by", Text, nullable=False),
    Column("set_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("withdrawn_by", Text),
    Column("withdrawn_at", DateTime(timezone=True)),
)
Index(
    "uq_readiness_overrides_current",
    readiness_overrides.c.source_id,
    readiness_overrides.c.issue_id,
    unique=True,
    postgresql_where=text("withdrawn_at IS NULL"),
)
