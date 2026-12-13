"""QA's INPROOM-44 bugs, each as it was found:
- INPROOM-295: a write target's page (or issue) must belong to the source it names;
- INPROOM-296: an agent step's write goes through the write gates, never an assertion;
- INPROOM-297: a completed write is reused only for the exact proposal hash;
- INPROOM-298: every refused tool call is audited as `tool.call` (DENIED)."""

import uuid

import pytest

from app.api_errors import ApiError
from app.tools import broker, writes
from tests import test_confluence_sources_integration as conf
from tests.fakes.tool_writes import FakeWrites
from tests.test_model_api_integration import e  # noqa: F401 - fixture: one uploaded, indexed document
from tests.test_tool_broker_integration import jira  # noqa: F401 - fixture: one selected Jira project
from tests.tool_helpers import approved, call, denials, started, write

pytestmark = pytest.mark.integration
env = conf.env
selected = conf.selected


@pytest.fixture
def fake():
    f = FakeWrites()
    for tool in writes.TARGETS:
        writes.install(tool, f)
    yield f
    for tool in writes.TARGETS:
        writes.install(tool, None)


# ---------------------------------------------------------------- INPROOM-295


@pytest.mark.parametrize(
    ("page", "why"),
    [("300", "page 300 is not in source"), ("999", "page 999 is not in source")],  # HR's page; unknown
)
def test_a_confluence_page_outside_the_named_space_is_refused(selected, fake, page, why):
    x = selected  # ENG is selected; page 300 belongs to HR, which is not
    ref = approved(x, {"source_id": x.sid, "page_id": page})
    r = write(x, "confluence.write", ref)
    assert (r.status_code, r.json()["code"]) == (403, "TOOL_SCOPE_DENIED"), r.text
    assert why in r.json()["detail"]
    assert fake.attempts == [] and denials(x, "confluence.write:%") == 1


def test_a_page_no_longer_current_in_the_space_is_refused(selected, fake, owner_engine):
    from sqlalchemy import text

    x = selected
    ref = approved(x, {"source_id": x.sid, "page_id": "101"})
    with owner_engine.begin() as conn:
        conn.execute(
            text("UPDATE confluence_pages SET status='DELETED' WHERE tenant_id=:t AND page_id='101'"),
            {"t": x.tenant},
        )
    r = write(x, "confluence.write", ref)
    assert (r.status_code, r.json()["code"]) == (403, "TOOL_SCOPE_DENIED")
    assert "page 101 is deleted" in r.json()["detail"] and fake.attempts == []


def test_a_new_page_in_the_selected_space_still_writes(selected, fake):
    x = selected
    ref = approved(x, {"source_id": x.sid})  # no page: create in the space
    assert write(x, "confluence.write", ref).status_code == 200
    assert len(fake.attempts) == 1


def test_a_jira_issue_outside_the_named_project_is_refused(jira, fake):  # noqa: F811
    x = jira  # project ABC is selected
    ref = approved(x, {"source_id": x.sid, "issue_key": "HR-7"})
    r = write(x, "jira.write", ref)
    assert (r.status_code, r.json()["code"]) == (403, "TOOL_SCOPE_DENIED")
    assert "issue HR-7 is not in Jira project ABC" in r.json()["detail"]
    assert fake.attempts == []


def test_a_jira_issue_in_the_named_project_writes(jira, fake):  # noqa: F811
    x = jira
    ref = approved(x, {"source_id": x.sid, "issue_key": "ABC-1"})
    assert write(x, "jira.write", ref).status_code == 200
    assert len(fake.attempts) == 1


# ---------------------------------------------------------------- INPROOM-296


def test_an_agent_write_gets_the_write_gates_not_an_assertion(e):  # noqa: F811
    started(e, ["knowledge.retrieve"], agent_tools=["confluence.write", "knowledge.retrieve"], key="agentic")
    starter = broker.runtime.Principal(user_id="alice", tenant_id=e.tenant, roles=frozenset({"tenant_admin"}))
    pid, iid = uuid.UUID(e.pid), uuid.UUID(e.iid)
    with pytest.raises(ApiError) as missing:
        broker.for_agent(starter, pid, iid, "confluence.write", {}, 1, {})
    assert missing.value.code == "PROPOSAL_REQUIRED"
    ref = {"entry": 1, "version": 1, "sha256": "0" * 64}
    with pytest.raises(ApiError) as none:
        broker.for_agent(starter, pid, iid, "confluence.write", {}, 1, {}, proposal=ref)
    assert none.value.code == "PROPOSAL_REQUIRED"  # no such proposal: the same gates as a person's
    with pytest.raises(ApiError) as own_input:
        broker.for_agent(starter, pid, iid, "confluence.write", {"text": "mine"}, 1, {}, proposal=ref)
    assert own_input.value.code == "TOOL_INPUT_INVALID"
    assert denials(e, "confluence.write:%") == 3


def test_a_person_calling_a_write_through_the_read_path_is_refused(e):  # noqa: F811
    url = started(e, ["confluence.write"])
    r = call(e, url, "confluence.write")  # no proposal
    assert (r.status_code, r.json()["code"]) == (409, "PROPOSAL_REQUIRED")


# ---------------------------------------------------------------- INPROOM-297


def test_a_completed_write_is_reused_only_for_its_exact_hash(selected, fake):
    x = selected
    ref = approved(x, {"source_id": x.sid, "page_id": "101"})
    assert write(x, "confluence.write", ref).json()["ledger"] == "sent"
    bad = write(x, "confluence.write", ref | {"sha256": "0" * 64})
    assert (bad.status_code, bad.json()["code"]) == (409, "PROPOSAL_CHANGED")
    assert bad.json()["current_sha256"] == ref["sha256"]
    again = write(x, "confluence.write", ref)
    assert (again.status_code, again.json()["ledger"]) == (200, "reused")
    assert len(fake.attempts) == 1


# ---------------------------------------------------------------- INPROOM-298


@pytest.mark.parametrize(
    ("case", "status", "code"),
    [
        ("entry", 409, "PROCESS_STATE_CHANGED"),
        ("invalid", 422, "TOOL_INPUT_INVALID"),
        ("nul", 422, "TOOL_INPUT_INVALID"),
        ("held", 409, "PROCESS_NOT_ACTIVE"),
    ],
)
def test_every_refused_call_is_audited(e, case, status, code):  # noqa: F811
    url = started(e, ["knowledge.retrieve"])
    q = {"query": "queue", "mode": "keyword"}
    if case == "held":
        h = e.h() | {"Idempotency-Key": uuid.uuid4().hex}
        assert e.client.post(f"{url}/hold", json={"reason": "x"}, headers=h).status_code == 200
    r = {
        "entry": lambda: call(e, url, "knowledge.retrieve", q, entry=2),
        "invalid": lambda: call(e, url, "knowledge.retrieve", {"nope": True}),
        "nul": lambda: call(e, url, "knowledge.retrieve", {"query": "a\x00b"}),
        "held": lambda: call(e, url, "knowledge.retrieve", q),
    }[case]()
    assert (r.status_code, r.json()["code"]) == (status, code)
    assert denials(e, f"knowledge.retrieve: {code}%") == 1
    reason = e.q("SELECT reason FROM audit_events WHERE tenant_id=:t AND action='tool.call'")
    assert "\x00" not in reason and "queue" not in reason  # no payload in the audit
    ok = "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='tool.call' AND outcome='SUCCESS'"
    assert e.q(ok) == 0
