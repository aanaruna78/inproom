"""The write adapter contract (INPROOM-293 / story INPROOM-44, agreed 2026-12-13).

A write tool applies exactly an approved proposal: the broker passes the proposal's target and its approved
body, never caller input, with an idempotency key that is the same on every attempt of that write. An
adapter passes the key to the provider where the provider supports one.

An adapter's `send` either returns the provider's result (a small JSON object: ids, links), or raises:
- `Refused`: the provider answered no; nothing was done. The write is recorded as failed;
- `NotSent`: nothing reached the provider (for example, the connection was refused). The next call sends it;
- anything else, including a timeout after sending: the result is unknown. The instance is held until a
  project admin settles it, so nothing is written twice on its own.

`timeout_s` bounds `send`; a write still `started` after that (plus a margin) is treated as unknown.

An adapter may also answer `lookup(call, tool, target, body, key)` (INPROOM-330): after an unknown result
the broker asks it whether the write is at the provider (found by the key it was sent with). A dict is the
provider's result, so the write succeeded; None means not found, and the instance is held as before.

A write may apply ONE item of an approved proposal (`part`, INPROOM-330): its body is that item, with a parent
named by `ref` resolved to the key the parent's own write returned.
Real adapters (Jira INPROOM-49, Confluence INPROOM-55, Git E09, tests E12) register with `install`; a write
tool without one answers TOOL_UNAVAILABLE after every other check.
"""

import uuid
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from app.tools.reads import Call


class Refused(Exception):  # noqa: N818 - an answer, not a fault
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details  # what the caller needs to act on it (INPROOM-330: a conflict's values)


class NotSent(Exception):  # noqa: N818
    def __init__(self, message: str = "not sent", retry_after: int | None = None):
        super().__init__(message)
        self.retry_after = retry_after  # seconds the provider asked to wait (a rate limit), if it said


class WriteAdapter(Protocol):
    timeout_s: int

    def send(self, call: Call, tool: str, target: dict[str, Any], body: Any, key: str) -> dict[str, Any]: ...


class _Target(BaseModel):
    model_config = ConfigDict(extra="forbid")


class JiraTarget(_Target):
    source_id: uuid.UUID = Field(description="One of the project's selected Jira projects")
    issue_key: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{0,9}-[0-9]{1,9}$")


class ConfluenceTarget(_Target):
    source_id: uuid.UUID = Field(description="One of the project's selected Confluence spaces")
    page_id: str | None = Field(default=None, pattern=r"^[0-9]{1,20}$")


class GitTarget(_Target):
    repository: str = Field(min_length=1, max_length=200, description="One of the project's repositories")
    pull_request: int = Field(ge=1)


class TestTarget(_Target):
    suite: str = Field(min_length=1, max_length=200)


TARGETS: dict[str, type[_Target]] = {
    "jira.write": JiraTarget,
    "confluence.write": ConfluenceTarget,
    "git.pr.comment": GitTarget,
    "test.run": TestTarget,
}

_ADAPTERS: dict[str, WriteAdapter] = {}


def _defaults() -> dict[str, WriteAdapter]:
    """The real adapters, used unless one is installed (tests install fakes; removing one restores this)."""
    from app.tools.jira_write import JiraWrite

    return {"jira.write": JiraWrite()}


def install(tool: str, adapter: WriteAdapter | None) -> None:
    """Register (or with None, remove) the adapter for a write tool."""
    if tool not in TARGETS:
        raise ValueError(f"{tool} is not a write tool")
    if adapter is None:
        _ADAPTERS.pop(tool, None)
    else:
        _ADAPTERS[tool] = adapter


def adapter(tool: str) -> WriteAdapter | None:
    if tool in _ADAPTERS:
        return _ADAPTERS[tool]
    return _defaults().get(tool)
