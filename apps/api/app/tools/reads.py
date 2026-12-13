"""Read tools (INPROOM-292 / story INPROOM-44): each runs the existing project-scoped reader, so its own
authorization, source status, visibility and ACL rules apply unchanged. The broker has already checked the
stage, the caller, the permission and the declared scope; the reader checks the project again.
"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import BaseModel
from starlette.requests import Request

from app.auth import Principal


@dataclass(frozen=True)
class Call:
    """One tool call: who, where, and the network transports (tests replace them with fakes)."""

    request: Request
    principal: Principal
    project_id: UUID
    transports: dict[str, Any]


def _json(value: Any) -> Any:
    return value.model_dump(mode="json") if isinstance(value, BaseModel) else value


def knowledge_search(c: Call, data: Any) -> Any:
    from app.modules import knowledge
    from app.modules.knowledge import SearchRequest

    payload = SearchRequest(**data.model_dump())
    return _json(knowledge.search(c.request, c.principal, c.project_id, payload))


def knowledge_retrieve(c: Call, data: Any) -> Any:
    from app.modules import knowledge
    from app.modules.knowledge import RetrieveRequest

    payload = RetrieveRequest(**data.model_dump())
    return _json(knowledge.retrieve(c.request, c.principal, c.project_id, payload))


def jira_read(c: Call, data: Any) -> Any:
    from app.modules.jira_issues import list_jira_issues

    return _json(
        list_jira_issues(
            c.request,
            c.principal,
            c.transports,
            c.project_id,
            data.source_id,
            page_token=data.page_token,
            updated_since=data.updated_since,
        )
    )


def confluence_read(c: Call, data: Any) -> Any:
    from app.modules.confluence_pages import get_page_content

    return _json(
        get_page_content(
            c.request,
            c.principal,
            c.transports,
            c.project_id,
            data.source_id,
            data.page_id,
            version=data.version,
        )
    )


def git_read(c: Call, data: Any) -> Any:
    from app.modules import code

    return _json(
        code.search(
            c.request,
            c.principal,
            c.project_id,
            q=data.q,
            kind=data.kind,
            language=data.language,
            repository=data.repository,
            branch=data.branch,
            limit=data.limit,
            cursor=data.cursor,
        )
    )
