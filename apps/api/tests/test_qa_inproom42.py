"""Independent INPROOM-42 QA probes; assertions describe required behavior."""

import copy

import pytest
import yaml

from app.modules import models
from app.sync import worker
from tests.test_confluence_sources_integration import env  # noqa: F401
from tests.test_model_api_integration import answer, e, fake  # noqa: F401
from tests.test_process_definitions_integration import publish
from tests.test_process_instances_integration import start
from tests.test_process_pins_integration import put
from tests.test_process_steps_integration import AGENTIC, ASK, drain, instance, research  # noqa: F401

pytestmark = pytest.mark.integration


def test_qa_migration_during_a_paid_call_requires_explicit_duplicate_consent(research, fake, monkeypatch):  # noqa: F811
    fake.script[:] = [answer(1)]
    original = models.run_as
    migrated = []
    iid = start(research, "acme-research", ASK)["id"]

    def migrate_during_call(*args, **kwargs):
        if not migrated:
            newer = copy.deepcopy(AGENTIC)
            newer.update(version=2, migrates_from={"from_version": 1, "stages": {}})
            assert publish(research, yaml.safe_dump(newer)).status_code == 201
            assert put(research, processes={"sdlc": 1, "stlc": 1, "acme-research": 2}).status_code == 200
            response = research.client.post(
                f"/v1/projects/{research.pid}/process-instances/migrate",
                json={"process": "acme-research", "instance_ids": [str(iid)]},
                headers=research.h() | {"Idempotency-Key": "qa42-migrate"},
            )
            assert response.status_code == 200, response.text
            migrated.append(response.json())
        return original(*args, **kwargs)

    monkeypatch.setattr(models, "run_as", migrate_during_call)
    drain(research)
    assert len(fake.requests) == 1, (
        f"Migration response {migrated}; provider sends={len(fake.requests)}; "
        f"instance stage={instance(research, iid)['stage']}. No duplicate-cost consent was requested."
    )
    assert migrated[0][0]["result"] == "refused"
    assert instance(research, iid)["process_version"] == 1
    response = research.client.post(
        f"/v1/projects/{research.pid}/process-instances/migrate",
        json={"process": "acme-research", "instance_ids": [str(iid)]},
        headers=research.h() | {"Idempotency-Key": "qa42-migrate-after-completion"},
    )
    assert response.status_code == 200 and response.json()[0]["result"] == "migrated"
    drain(research)
    assert instance(research, iid)["process_version"] == 2
    assert instance(research, iid)["stage"] == "review"
    assert len(fake.requests) == 1


def test_qa_an_accepted_agent_evidence_requirement_can_be_satisfied(e, fake, owner_engine):  # noqa: F811
    from tests.test_process_steps_integration import now_due

    definition = copy.deepcopy(AGENTIC)
    definition["stages"][0]["evidence"] = ["document"]
    response = publish(e, yaml.safe_dump(definition))
    assert response.status_code in (201, 422), response.text
    if response.status_code == 422:  # Refusing an unsupported contract before running it is safe too.
        assert response.json()["code"] == "PROCESS_DEFINITION_INVALID"
        assert any(p["path"] == "stages[0].evidence" for p in response.json()["errors"])
        assert e.q("SELECT count(*) FROM process_definitions WHERE tenant_id=:t") == 0
        return
    assert put(e, processes={"sdlc": 1, "stlc": 1, "acme-research": 1}).status_code == 200
    fake.script[:] = [answer(1)]
    iid = start(e, "acme-research", ASK)["id"]
    evidence = e.client.post(
        f"/v1/projects/{e.pid}/process-instances/{iid}/evidence",
        json={"kind": "document", "ref": "qa42-proof", "expected_entry": 1},
        headers=e.h() | {"Idempotency-Key": "qa42-agent-evidence"},
    )
    drain(e)
    now_due(owner_engine, e, "sync_jobs", "run_after", iid)
    drain(e)
    row = instance(e, iid)
    assert row["stage"] == "review", (
        f"Accepted definition cannot advance: evidence API={evidence.status_code} {evidence.json()}; "
        f"instance={row['stage']}/{row['status']}; provider sends={len(fake.requests)}"
    )


def test_qa_an_overdue_timer_does_not_send_an_agent_call(research, fake, owner_engine):  # noqa: F811
    from tests.test_process_steps_integration import now_due

    newer = copy.deepcopy(AGENTIC)
    newer.update(version=2, migrates_from={"from_version": 1, "stages": {}})
    newer["stages"][0]["timeout_seconds"] = 60
    assert publish(research, yaml.safe_dump(newer)).status_code == 201
    assert put(research, processes={"sdlc": 1, "stlc": 1, "acme-research": 2}).status_code == 200
    iid = start(research, "acme-research", ASK)["id"]
    now_due(owner_engine, research, "process_instances", "due_at", iid)
    worker.schedule_tick(research.tenant)
    drain(research)
    assert instance(research, iid)["status"] == "failed"
    assert fake.requests == []


def test_qa_legacy_blocked_success_survives_repeated_api_resumes(e, fake, monkeypatch):  # noqa: F811
    """Seed a formerly valid version; test the real API and durable ledger under current validation."""
    from app.processes import validate

    definition = copy.deepcopy(AGENTIC)
    definition["stages"][0]["evidence"] = ["document"]
    original = validate.check
    with monkeypatch.context() as seed:
        seed.setattr(
            validate,
            "check",
            lambda d, tasks=None: [p for p in original(d, tasks) if p.path != "stages[0].evidence"],
        )
        assert publish(e, yaml.safe_dump(definition)).status_code == 201
    assert put(e, processes={"sdlc": 1, "stlc": 1, "acme-research": 1}).status_code == 200
    fake.script[:] = [answer(1)]
    iid = start(e, "acme-research", ASK)["id"]
    base = f"/v1/projects/{e.pid}/process-instances/{iid}"
    for round_no in range(4):
        if round_no:
            response = e.client.post(
                base + "/resume",
                json={"reason": "QA verify a known result is reused"},
                headers=e.h() | {"Idempotency-Key": f"qa42-resume-{round_no}"},
            )
            assert response.status_code == 200, response.text
        drain(e)
        detail = e.client.get(base, headers=e.h()).json()
        assert (detail["stage"], detail["status"], detail["hold"]["code"]) == (
            "ask",
            "held",
            "PROCESS_STAGE_BLOCKED",
        )
        assert "evidence" in detail["hold"]["message"]
        assert len(detail["effects"]) == 1
        assert (detail["effects"][0]["status"], detail["effects"][0]["sends"]) == ("succeeded", 1)
        assert len(fake.requests) == 1
