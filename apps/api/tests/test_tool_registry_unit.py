"""INPROOM-292 (story INPROOM-44): the registry declares every catalogue tool, and provider failures map to
actionable codes that say whether trying again may help."""

import httpx
import pytest
from pydantic import ValidationError

from app.api_errors import ApiError
from app.processes import catalog
from app.tools import broker, registry


def test_every_catalogue_tool_is_declared_with_kind_permission_and_scope():
    tools = registry.tools()
    assert set(tools) == catalog.TOOLS
    for t in tools.values():
        assert t.kind in ("read", "write") and t.scope in (
            "knowledge",
            "jira",
            "confluence",
            "git",
            "ci",
            "test",
        )
        assert t.permission == ("project.read" if t.kind == "read" else "process.execute")
    writes = {n for n, t in tools.items() if t.kind == "write"}
    assert writes == {"jira.write", "confluence.write", "git.pr.comment", "test.run"}
    assert {n for n, t in tools.items() if t.available} == {
        "knowledge.search",
        "knowledge.retrieve",
        "jira.read",
        "confluence.read",
        "git.read",
        "jira.write",  # the real Jira write adapter (INPROOM-330); the other writes have none yet
    }


@pytest.mark.parametrize(
    ("raised", "status", "code", "retryable"),
    [
        (ApiError(422, "CREDENTIAL_INVALID", "t"), 409, "TOOL_CREDENTIAL_INVALID", False),
        (ApiError(422, "NOT_FOUND_OR_NO_ACCESS", "t"), 404, "TOOL_NOT_FOUND_OR_NO_ACCESS", False),
        (ApiError(503, "PROVIDER_RATE_LIMITED", "t", retry_after=42), 429, "TOOL_RATE_LIMITED", True),
        (ApiError(502, "PROVIDER_UNAVAILABLE", "t"), 502, "TOOL_PROVIDER_UNAVAILABLE", True),
        (ApiError(502, "PROVIDER_ERROR", "t"), 502, "TOOL_PROVIDER_UNAVAILABLE", True),
        (httpx.ReadTimeout("slow"), 504, "TOOL_TIMEOUT", True),
        (ApiError(409, "SOURCE_PAUSED", "t"), 409, "SOURCE_PAUSED", False),
        (ApiError(503, "EMBEDDING_UNAVAILABLE", "t"), 503, "EMBEDDING_UNAVAILABLE", True),
    ],
)
def test_failures_map_to_actionable_codes(raised, status, code, retryable):
    out = broker._mapped("jira.read", raised)
    assert (out.status, out.code, out.extra["retryable"], out.extra["tool"]) == (
        status,
        code,
        retryable,
        "jira.read",
    )
    if code == "TOOL_RATE_LIMITED":
        assert out.extra["retry_after"] == 42


def test_inputs_are_checked_against_each_tools_schema():
    jira = registry.get("jira.read")
    with pytest.raises(ValidationError):
        jira.input.model_validate({"source_id": "x"})
    with pytest.raises(ValidationError):
        registry.get("git.read").input.model_validate({"q": "a", "kind": "nope"})
    with pytest.raises(ValidationError):
        registry.get("knowledge.retrieve").input.model_validate({"query": "a", "extra": 1})
