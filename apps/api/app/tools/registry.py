"""The tool registry (INPROOM-292 / story INPROOM-44, agreed 2026-12-13).

Every tool in the process catalogue (`app.processes.catalog.TOOLS`) is declared here, with:
- `kind`: `read`, or `write` (a write runs exactly an approved proposal: INPROOM-293);
- `permission`: the project permission the caller needs, on top of acting on the stage;
- `scope`: what it may touch: the project's knowledge, or its selected Jira projects, Confluence spaces or
  repositories. The broker refuses an input outside it before anything is called (`TOOL_SCOPE_DENIED`);
- `input`: the input schema (reads), checked before the call;
- `adapter`: what runs the call, or None (`TOOL_UNAVAILABLE`).

A test checks the registry and the catalogue name the same tools.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.modules.code import KINDS, LANGUAGES
from app.modules.knowledge import RetrieveRequest, SearchRequest

Kind = Literal["read", "write"]
Scope = Literal["knowledge", "jira", "confluence", "git", "ci", "test"]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class KnowledgeSearchIn(SearchRequest):
    model_config = ConfigDict(extra="forbid")


class KnowledgeRetrieveIn(RetrieveRequest):
    model_config = ConfigDict(extra="forbid")


class JiraReadIn(_Input):
    source_id: uuid.UUID = Field(description="One of the project's selected Jira projects")
    page_token: str | None = Field(default=None, max_length=2000)
    updated_since: datetime | None = None


class ConfluenceReadIn(_Input):
    source_id: uuid.UUID = Field(description="One of the project's selected Confluence spaces")
    page_id: str = Field(pattern=r"^[0-9]{1,20}$")
    version: int | None = Field(default=None, ge=1)


class GitReadIn(_Input):
    q: str = Field(min_length=1, max_length=200)
    kind: str | None = Field(default=None, pattern=f"^({KINDS})$")
    language: str | None = Field(default=None, pattern=f"^({LANGUAGES})$")
    repository: str | None = Field(default=None, max_length=200, description="A selected repository")
    branch: str | None = Field(default=None, max_length=255)
    limit: int = Field(default=50, ge=1, le=200)
    cursor: str | None = Field(default=None, max_length=600)


class NoInput(_Input):
    pass


@dataclass(frozen=True)
class Tool:
    name: str
    kind: Kind
    permission: str
    scope: Scope
    input: type[BaseModel]
    adapter: Callable[..., Any] | None
    description: str

    @property
    def available(self) -> bool:
        if self.kind == "write":
            from app.tools import writes

            return writes.adapter(self.name) is not None
        return self.adapter is not None


def _registry() -> dict[str, Tool]:
    from app.tools import reads

    read = "project.read"
    write = "process.execute"  # and, for every write, a fresh approved proposal (INPROOM-293)
    tools = [
        Tool(
            "knowledge.search",
            "read",
            read,
            "knowledge",
            KnowledgeSearchIn,
            reads.knowledge_search,
            "Semantic search over the project's visible knowledge",
        ),
        Tool(
            "knowledge.retrieve",
            "read",
            read,
            "knowledge",
            KnowledgeRetrieveIn,
            reads.knowledge_retrieve,
            "Hybrid retrieval over the project's visible knowledge",
        ),
        Tool(
            "jira.read",
            "read",
            read,
            "jira",
            JiraReadIn,
            reads.jira_read,
            "Issues of one of the project's selected Jira projects",
        ),
        Tool(
            "confluence.read",
            "read",
            read,
            "confluence",
            ConfluenceReadIn,
            reads.confluence_read,
            "One in-scope page of one of the project's selected Confluence spaces",
        ),
        Tool(
            "git.read",
            "read",
            read,
            "git",
            GitReadIn,
            reads.git_read,
            "Code search in the project's selected repositories",
        ),
        Tool("ci.read", "read", read, "ci", NoInput, None, "Build results: no adapter yet"),
        Tool("jira.write", "write", write, "jira", NoInput, None, "Apply an approved proposal in Jira"),
        Tool(
            "confluence.write",
            "write",
            write,
            "confluence",
            NoInput,
            None,
            "Apply an approved proposal in Confluence",
        ),
        Tool(
            "git.pr.comment",
            "write",
            write,
            "git",
            NoInput,
            None,
            "Comment an approved proposal on a pull request",
        ),
        Tool("test.run", "write", write, "test", NoInput, None, "Run an approved test plan"),
    ]
    return {t.name: t for t in tools}


_TOOLS: dict[str, Tool] | None = None


def tools() -> dict[str, Tool]:
    global _TOOLS
    if _TOOLS is None:
        _TOOLS = _registry()
    return _TOOLS


def get(name: str) -> Tool | None:
    return tools().get(name)
