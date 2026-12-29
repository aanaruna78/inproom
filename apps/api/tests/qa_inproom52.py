"""Independent functional QA for readiness, only synthetic local providers."""

import copy
import json

import pytest

from tests import test_readiness_integration as ri
from tests import test_readiness_model_integration as rmi
from tests import test_sprint_sync_integration as ss

env, rdy, fake, docs = ri.env, ri.rdy, rmi.fake, rmi.docs
pytestmark = pytest.mark.integration


@pytest.mark.parametrize("sample", range(12))
def test_readiness_context_only_checks_stories_with_relevant_documents(docs, fake, sample):
    e = docs
    run, stories = rmi.run_sprint(e)
    sent = []
    for _, _, body in fake.requests:
        if body:
            user = [m for m in body["messages"] if m["role"] == "user"][-1]["content"]
            evidence = json.loads(user)["evidence"]
            sent.append(
                {
                    "story": evidence[0]["heading"],
                    "documents": [x for x in evidence if x["source"] == "document"],
                }
            )
    checks = {k: [c for c in s["checks"] if c["check"] == "context"] for k, s in stories.items()}
    diagnostic = {"sample": sample, "counts": run["counts"], "sent": sent, "checks": checks}
    print("QA_READINESS_CONTEXT", json.dumps(diagnostic, default=str))
    assert run["counts"]["model_calls"] == 2, diagnostic
    assert sorted(x["story"].split(" ", 1)[0] for x in sent) == ["RDY-13", "RDY-7"], diagnostic


def test_actual_200_story_cap_and_all_result_pages(rdy):
    e = rdy
    template = next(i for i in e.jira.projects["RDY"].issues if i["key"] == "RDY-20")
    for n in range(205):
        extra = copy.deepcopy(template)
        extra |= {"id": str(90000 + n), "key": f"RDY-{1000 + n}"}
        extra["fields"]["updated"] = "2026-12-15T10:00:00.000+0000"
        e.jira.projects["RDY"].issues.append(extra)
    ss.sync(e, full=True)
    started = ri.start(e, source_id=e.sid, backlog=True)
    assert started.status_code == 202, started.text
    run_id = started.json()["id"]
    assert ri.work(e)["status"] == "SUCCEEDED"
    run = e.client.get(f"{ri.base(e)}/runs/{run_id}", headers=e.h()).json()
    rows, _ = ri.every(e, run_id, limit=37)
    diagnostic = {"counts": run["counts"], "rows": len(rows), "unique": len({r["issue_id"] for r in rows})}
    print("QA_READINESS_CAP", json.dumps(diagnostic))
    assert run["counts"]["in_scope"] == 210 and run["counts"]["left_out"] == 10, diagnostic
    assert len(rows) == len({r["issue_id"] for r in rows}) == 200, diagnostic
    assert all(int(r["key"].split("-")[1]) >= 1000 for r in rows), diagnostic
    assert sum(run["counts"][s] for s in ("ready", "clarification", "review")) == 200
    assert e.jira.writes == []
