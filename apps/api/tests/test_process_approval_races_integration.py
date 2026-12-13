"""INPROOM-287 (story INPROOM-43 AC 2, 6): races between submissions, votes and source changes resolve to one
consistent result, and replays of a submission or a vote return the first result without counting twice."""

import threading
import uuid

import pytest

from tests import test_confluence_sources_integration as conf
from tests.test_model_api_integration import e  # noqa: F401 - fixture
from tests.test_process_approvals_integration import leads, new_revision, status, vote
from tests.test_process_proposals_integration import at_check, propose  # noqa: F401 - fixture

pytestmark = pytest.mark.integration
env = conf.env


def together(*calls):
    """Run the calls at the same moment; return their results in order."""
    gate, out = threading.Barrier(len(calls)), [None] * len(calls)

    def run(i, call):
        gate.wait()
        out[i] = call()

    threads = [threading.Thread(target=run, args=(i, c)) for i, c in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def instance(x):
    return x.client.get(x.base, headers=x.h()).json()


def test_a_vote_racing_a_new_version_never_counts_for_the_new_one(at_check):  # noqa: F811
    x = at_check
    tl, _ = leads(x)
    v1 = propose(x).json()
    voted, submitted = together(lambda: vote(x, tl, v1), lambda: propose(x, body={"steps": ["c"]}))
    assert submitted.status_code == 201 and submitted.json()["version"] == 2
    assert voted.status_code in (200, 409), voted.text
    if voted.status_code == 409:  # the new version was first
        assert voted.json()["code"] == "PROPOSAL_CHANGED"
    assert status(x, 1)["status"] == "superseded"
    assert status(x, 2)["approvals"] == [] and instance(x)["stage"] == "check"


def test_the_same_submission_twice_at_once_makes_one_version(at_check):  # noqa: F811
    x = at_check
    a, b = together(lambda: propose(x), lambda: propose(x))
    assert sorted((a.status_code, b.status_code)) == [200, 201]
    assert a.json()["sha256"] == b.json()["sha256"] and a.json()["version"] == b.json()["version"] == 1
    assert len(x.client.get(x.base + "/proposals", headers=x.h()).json()) == 1


def test_a_vote_racing_a_source_change_leaves_no_fresh_approval(at_check):  # noqa: F811
    x = at_check
    tl, _ = leads(x)
    v1 = propose(x).json()
    voted, _ = together(lambda: vote(x, tl, v1), lambda: new_revision(x))
    assert voted.status_code in (200, 409), voted.text
    if voted.status_code == 409:  # the new revision was first
        assert voted.json()["code"] == "PROPOSAL_STALE"
    a = status(x, 1)
    assert (a["status"], a["approvals"]) == ("stale", [])


def test_two_last_approvals_at_once_move_the_stage_once(at_check):  # noqa: F811
    x = at_check
    tl, tl2 = leads(x)
    v1 = propose(x).json()
    a, b = together(lambda: vote(x, tl, v1), lambda: vote(x, tl2, v1))
    assert (a.status_code, b.status_code) == (200, 200)
    assert {a.json()["stage"], b.json()["stage"]} == {"check", "finished"}
    moves = [s for s in instance(x)["steps"] if s["outcome"] == "approved"]
    assert len(moves) == 1 and sorted(moves[0]["detail"]["approvers"]) == ["tl", "tl2"]


def test_replays_return_the_first_result_and_count_once(at_check):  # noqa: F811
    x = at_check
    tl, tl2 = leads(x)
    body = {"summary": "Plan v1", "body": {"steps": ["a"]}, "sources": [str(x.doc)], "expected_entry": 2}
    key = {"Idempotency-Key": uuid.uuid4().hex}
    first = x.client.post(x.base + "/proposals", json=body, headers=x.dev | key)
    again = x.client.post(x.base + "/proposals", json=body, headers=x.dev | key)
    assert (first.status_code, again.status_code) == (201, 201) and first.json() == again.json()
    changed = x.client.post(x.base + "/proposals", json=body | {"summary": "other"}, headers=x.dev | key)
    assert (changed.status_code, changed.json()["code"]) == (422, "IDEMPOTENCY_KEY_REUSED")
    p = first.json()
    ballot = {"decision": "approve", "expected_entry": 2, "proposal_version": 1}
    ballot["proposal_sha256"] = p["sha256"]
    key = {"Idempotency-Key": uuid.uuid4().hex}
    v, w = (x.client.post(x.base + "/votes", json=ballot, headers=tl | key) for _ in range(2))
    assert (v.status_code, w.status_code) == (200, 200) and v.json() == w.json()
    assert x.q("SELECT count(*) FROM process_votes WHERE tenant_id=:t") == 1
    assert status(x, 1)["approvals"] == ["tl"]
    assert vote(x, tl2, p).json()["stage"] == "finished"
