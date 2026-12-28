import re
import uuid
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response

from app.config import get_settings
from app.errors import install_error_handlers
from app.health import router as health_router
from app.me import router as me_router
from app.modules.audit_evidence import router as audit_evidence_router
from app.modules.audit_retention import router as audit_retention_router
from app.modules.breakdown import router as breakdown_router
from app.modules.breakdown_batch import router as breakdown_batch_router
from app.modules.breakdown_browse import router as breakdown_browse_router
from app.modules.breakdown_links import router as breakdown_links_router
from app.modules.breakdown_match import router as breakdown_match_router
from app.modules.breakdown_move import router as breakdown_move_router
from app.modules.breakdown_publish import router as breakdown_publish_router
from app.modules.breakdown_remove import router as breakdown_remove_router
from app.modules.breakdown_review import router as breakdown_review_router
from app.modules.breakdown_runs import router as breakdown_runs_router
from app.modules.breakdown_trace import router as breakdown_trace_router
from app.modules.code import router as code_router
from app.modules.confluence_pages import router as confluence_pages_router
from app.modules.confluence_sources import router as confluence_sources_router
from app.modules.connection_health import router as connection_health_router
from app.modules.connections import router as connections_router
from app.modules.content import router as content_router
from app.modules.documents import router as documents_router
from app.modules.graph import router as graph_router
from app.modules.jira_issues import router as jira_issues_router
from app.modules.jira_sources import router as jira_sources_router
from app.modules.knowledge import router as knowledge_router
from app.modules.members import router as members_router
from app.modules.memory import router as memory_router
from app.modules.migration import router as migration_router
from app.modules.model_budget import router as model_budget_router
from app.modules.model_keys import router as model_keys_router
from app.modules.model_policy import router as model_policy_router
from app.modules.models import router as models_router
from app.modules.process_instances import router as process_instances_router
from app.modules.process_tools import router as process_tools_router
from app.modules.processes import router as processes_router
from app.modules.projects import router as projects_router
from app.modules.provenance import router as provenance_router
from app.modules.readiness import router as readiness_router
from app.modules.requirement_analysis import router as requirement_analysis_router
from app.modules.requirements import router as requirements_router
from app.modules.settings import router as settings_router
from app.modules.source_policy import router as source_policy_router
from app.modules.sources import router as sources_router
from app.modules.sync_status import router as sync_status_router
from app.modules.webhooks import router as webhooks_router
from app.modules.workspaces import router as workspaces_router
from app.sprints.board import router as sprint_board_router

TRACE_HEADER = "X-Trace-Id"
_SAFE_TRACE = re.compile(r"^[A-Za-z0-9._-]{8,64}$")


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="INPROOM API",
        version=settings.version,
        description="Intelligent Process Orchestration & Management - control-plane API.",
    )

    @app.middleware("http")
    async def trace_id(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        incoming = request.headers.get(TRACE_HEADER, "")
        request.state.trace_id = incoming if _SAFE_TRACE.match(incoming) else uuid.uuid4().hex
        response = await call_next(request)
        response.headers[TRACE_HEADER] = request.state.trace_id
        return response

    install_error_handlers(app)
    app.include_router(health_router)
    app.include_router(me_router)
    app.include_router(workspaces_router)
    app.include_router(projects_router)
    app.include_router(members_router)
    app.include_router(settings_router)
    # before connections: /v1/connections/attention must not be read as /v1/connections/{connection_id}
    app.include_router(connection_health_router)
    app.include_router(connections_router)
    app.include_router(sources_router)
    app.include_router(jira_sources_router)
    app.include_router(jira_issues_router)
    app.include_router(confluence_sources_router)
    app.include_router(confluence_pages_router)
    app.include_router(sync_status_router)
    app.include_router(migration_router)
    app.include_router(provenance_router)  # before content: its item route catches every longer path
    app.include_router(content_router)
    app.include_router(documents_router)
    app.include_router(code_router)
    app.include_router(source_policy_router)
    app.include_router(knowledge_router)
    app.include_router(graph_router)
    app.include_router(memory_router)
    app.include_router(models_router)
    app.include_router(model_budget_router)
    app.include_router(model_keys_router)
    app.include_router(processes_router)
    app.include_router(process_instances_router)
    app.include_router(process_tools_router)
    app.include_router(audit_evidence_router)
    app.include_router(audit_retention_router)
    app.include_router(requirements_router)
    app.include_router(requirement_analysis_router)
    app.include_router(breakdown_router)
    app.include_router(breakdown_runs_router)
    app.include_router(breakdown_match_router)
    app.include_router(breakdown_review_router)
    app.include_router(breakdown_publish_router)
    app.include_router(breakdown_links_router)
    app.include_router(breakdown_remove_router)
    app.include_router(breakdown_move_router)
    app.include_router(breakdown_batch_router)
    app.include_router(breakdown_browse_router)
    app.include_router(sprint_board_router)
    app.include_router(readiness_router)
    app.include_router(breakdown_trace_router)
    app.include_router(model_policy_router)
    app.include_router(webhooks_router)
    return app


app = create_app()
