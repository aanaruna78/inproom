"""Positive agent write regression for the INPROOM-296 dispatch fix."""

import uuid

import pytest
import yaml

from app.auth import Principal
from app.tools import broker
from tests import test_confluence_sources_integration as conf
from tests import tool_helpers
from tests.test_tool_writes_integration import fake  # noqa: F401

env, selected = conf.env, conf.selected
pytestmark = pytest.mark.integration


def test_approved_agent_write_uses_the_same_once_only_ledger(selected, fake, monkeypatch):  # noqa: F811
    original = tool_helpers.write_definition

    def agent_definition(*args, **kwargs):
        d = yaml.safe_load(original(*args, **kwargs))
        stage = next(s for s in d["stages"] if s["id"] == "apply")
        stage.pop("roles")
        stage.update(kind="agent", agent={"task": "knowledge.answer@1"})
        d["transitions"].append({"from": "apply", "to": "finished", "outcome": "failed"})
        return yaml.safe_dump(d)

    monkeypatch.setattr(tool_helpers, "write_definition", agent_definition)
    original_post = tool_helpers.post

    def with_inputs(e, path, body, headers):
        if path.endswith("/process-instances") and "process" in body:
            body = body | {"inputs": {"apply": {"question": "Which queue?"}}}
        return original_post(e, path, body, headers)

    monkeypatch.setattr(tool_helpers, "post", with_inputs)
    x = selected
    ref = tool_helpers.approved(x, {"source_id": x.sid, "page_id": "101"})
    starter = Principal(user_id="alice", tenant_id=x.tenant, roles=frozenset({"tenant_admin"}))
    args = (starter, uuid.UUID(x.pid), uuid.UUID(x.iid), "confluence.write", {}, 3, {})
    first = broker.for_agent(*args, proposal=ref)
    second = broker.for_agent(*args, proposal=ref)
    assert first["ledger"] == "sent" and second["ledger"] == "reused"
    assert first["result"] == second["result"] and len(fake.attempts) == 1
