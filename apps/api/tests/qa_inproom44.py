"""Independent functional acceptance checks for INPROOM-44; local fakes only."""

import uuid

import pytest

from app.api_errors import ApiError
from app.tools import broker
from tests import test_confluence_sources_integration as conf
from tests.test_model_api_integration import e  # noqa: F401
from tests.test_tool_writes_integration import fake  # noqa: F401
from tests.tool_helpers import approved, call, denials, post, started, write

env, selected = conf.env, conf.selected
pytestmark = pytest.mark.integration


@pytest.mark.parametrize("case", ["entry", "invalid", "nul", "held"])
def test_refused_call_has_tool_call_denial_audit(e, case):  # noqa: F811
    url = started(e, ["knowledge.retrieve"])
    data = {"query": "queue", "mode": "keyword"}
    entry = 1
    if case == "entry":
        entry = 2
    elif case == "invalid":
        data = {"nope": True}
    elif case == "nul":
        data = {"query": "a\x00b"}
    else:
        assert post(e, url + "/hold", {"reason": "paused"}, e.h()).status_code == 200
    before = denials(e)
    response = call(e, url, "knowledge.retrieve", data, entry=entry)
    assert response.status_code in (409, 422), response.text
    assert denials(e) == before + 1, f"Missing tool.call DENIED for {case}: {response.json()}"


@pytest.mark.parametrize("failed", [False, True])
def test_write_outcome_has_audit(selected, fake, failed):  # noqa: F811
    x = selected
    ref = approved(x, {"source_id": x.sid, "page_id": "101"})
    if failed:
        fake.modes = ["refuse"]
    response = write(x, "confluence.write", ref)
    assert response.status_code == (409 if failed else 200), response.text
    count = x.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='tool.write'")
    assert count == 1, f"Write has no tool.write audit; response={response.json()}"


def test_agent_write_has_a_controlled_missing_proposal_error(e):  # noqa: F811
    started(e, ["knowledge.retrieve"], agent_tools=["confluence.write"], key="agentic")
    starter = broker.runtime.Principal(user_id="alice", tenant_id=e.tenant, roles=frozenset({"tenant_admin"}))
    with pytest.raises(ApiError) as caught:
        broker.for_agent(starter, uuid.UUID(e.pid), uuid.UUID(e.iid), "confluence.write", {}, 1, {})
    assert caught.value.code in ("PROPOSAL_REQUIRED", "TOOL_UNAVAILABLE")


def test_ledger_retry_still_checks_named_hash(selected, fake):  # noqa: F811
    x = selected
    ref = approved(x, {"source_id": x.sid, "page_id": "101"})
    assert write(x, "confluence.write", ref).status_code == 200
    wrong = write(x, "confluence.write", ref | {"sha256": "0" * 64})
    assert (wrong.status_code, wrong.json().get("code")) == (409, "PROPOSAL_CHANGED"), wrong.text
    assert len(fake.attempts) == 1


def test_confluence_target_page_matches_selected_space(selected, fake):  # noqa: F811
    x = selected
    assert x.conf.pages[300].space == "HR"
    # This project selected ENG, while page300 belongs to HR in the local fake site.
    ref = approved(x, {"source_id": x.sid, "page_id": "300"})
    response = write(x, "confluence.write", ref)
    assert (response.status_code, response.json().get("code")) == (
        403,
        "TOOL_SCOPE_DENIED",
    ), f"Out-of-space target reached adapter: response={response.text}; sends={fake.attempts}"
    assert fake.attempts == []
