"""INPROOM-316 (story INPROOM-47 AC 10, 11): breakdown runs under trouble. A provider outage, a timeout and a
malformed answer end the run with an actionable code and leave nothing half-written; a worker stopped
mid-run is rerun and stores each step once; a source hidden mid-run is left out of the steps after it;
concurrent edits and decisions conflict instead of overwriting; a duplicate run request gives one run."""

import json
from dataclasses import replace

import pytest
from sqlalchemy import text

from app.sync import worker
from tests import test_breakdown_generation_integration as gen
from tests.fakes.models import responder
from tests.test_requirements_intake_integration import drain

pytestmark = pytest.mark.integration
env, fake = gen.env, gen.fake
approved_baseline, run, start, tree, decide, node = (
    gen.approved_baseline,
    gen.run,
    gen.start,
    gen.tree,
    gen.decide,
    gen.node,
)


def count(e, table, where="true", **params):
    return e.q(f"SELECT count(*) FROM {table} WHERE tenant_id=:t AND {where}", **params)


@pytest.mark.parametrize(
    ("script", "code"),
    [
        ([{"sleep": 5, "text": "{}"}], "MODEL_TIMEOUT"),
        ([{"status": 503}], "MODEL_OVERLOADED"),
        ([{"text": "not json"}, {"text": "still not json"}], "MODEL_OUTPUT_INVALID"),
    ],
    ids=["timeout", "outage", "malformed"],
)
def test_model_trouble_ends_the_run_with_a_code_and_writes_nothing(env, fake, monkeypatch, script, code):
    e = env
    from app.breakdown import generate

    monkeypatch.setattr(
        generate, "BREAKDOWN_OUTLINE", replace(generate.BREAKDOWN_OUTLINE, timeout_seconds=2.0)
    )
    baseline = approved_baseline(e)
    fake.script = script
    failed = run(e, action="generate", baseline_id=baseline)
    assert (failed["status"], failed["error"]["code"]) == ("failed", code), failed
    assert failed["error"]["step"] == "outline"
    assert count(e, "breakdown_suggestions") == 0 and count(e, "breakdown_nodes") == 0
    assert gen.audits(e, "breakdown.run.failed") == 1
    fake.script = [{"text": responder}]
    again = run(e, action="generate", baseline_id=baseline)  # the same request, later, recovers
    assert again["status"] == "succeeded" and len(tree(e)["suggestions"]) == 3


def test_a_worker_stopped_mid_run_is_rerun_and_stores_each_step_once(env, fake, owner_engine, monkeypatch):
    e = env
    baseline = approved_baseline(e)
    queued = start(e, action="generate", baseline_id=baseline).json()
    from app.modules import models as model_runs

    real = model_runs.run_typed

    def crash(*args, **kwargs):
        raise SystemExit("the worker stopped")  # not an ApiError: nothing is settled

    monkeypatch.setattr(model_runs, "run_typed", crash)
    with pytest.raises(SystemExit):
        worker.run_once("w1", transports={}, schedule=False, tenant=e.tenant)
    status = e.client.get(f"{gen.base(e)}/runs/{queued['id']}", headers=e.h()).json()["status"]
    assert status == "running"
    monkeypatch.setattr(model_runs, "run_typed", real)
    with owner_engine.begin() as conn:  # the lease runs out
        conn.execute(
            text("UPDATE sync_jobs SET locked_until=now() - interval '1 second' WHERE tenant_id=:t"),
            {"t": e.tenant},
        )
    while worker.run_once("w2", transports={}, schedule=True, tenant=e.tenant) is not None:
        pass
    done = e.client.get(f"{gen.base(e)}/runs/{queued['id']}", headers=e.h()).json()
    assert done["status"] == "succeeded", done
    assert len(tree(e)["suggestions"]) == 3  # one Epic and two Stories, each once
    assert count(e, "breakdown_runs") == 1


def test_a_source_hidden_mid_run_is_left_out_of_the_steps_after_it(env, fake):
    e = env
    spec = ("spec.md", b"# Spec\n\nOrders ship within 2 days.\n")
    baseline = approved_baseline(e, text="Users sign in with the company SSO.", files=[spec])
    queued = start(e, action="generate", baseline_id=baseline).json()
    assert worker.run_once("w", transports={}, schedule=False, tenant=e.tenant) is not None  # the outline
    doc = e.q("SELECT external_id FROM source_objects WHERE tenant_id=:t AND source_kind='upload'")
    assert e.client.delete(f"/v1/projects/{e.pid}/documents/{doc}", headers=e.h()).status_code == 204
    before = len(fake.requests)
    drain(e)
    done = e.client.get(f"{gen.base(e)}/runs/{queued['id']}", headers=e.h()).json()
    assert done["status"] == "succeeded", done
    later = [body for _, _, body in fake.requests[before:] if body]
    leaked = [b["messages"][-1]["content"] for b in later if "Orders ship" in str(b)]
    assert later and not leaked, leaked  # never sent after it was hidden
    assert [x["n"] for x in done["progress"]["excluded"]] == [2]
    withheld = [s for s in tree(e)["suggestions"] if s["withheld"]]
    assert withheld and all("Orders" not in str(s["payload"]) for s in withheld)


def test_concurrent_edits_and_decisions_conflict_instead_of_overwriting(env, fake):
    e = env
    epic = node(e, "epic", title="Billing")
    first = e.client.patch(
        f"{gen.base(e)}/nodes/{epic['id']}", json={"title": "Billing v2"}, headers=e.h(**{"If-Match": '"1"'})
    )
    second = e.client.patch(
        f"{gen.base(e)}/nodes/{epic['id']}", json={"title": "Invoices"}, headers=e.h(**{"If-Match": '"1"'})
    )
    assert first.status_code == 200 and second.status_code == 412
    assert second.json()["current"]["title"] == "Billing v2"
    baseline = approved_baseline(e)
    run(e, action="generate", baseline_id=baseline)
    s = tree(e)["suggestions"][0]
    one, two = decide(e, s, include_children=False), decide(e, s, include_children=False)
    assert one.status_code == 200 and two.status_code in (409, 412)
    assert count(e, "breakdown_nodes", "title='Core capability'") == 1


def test_a_duplicate_run_request_gives_one_run(env, fake):
    e = env
    baseline = approved_baseline(e)
    key = {"Idempotency-Key": "same-run"}
    a = start(e, headers=e.h(**key), action="generate", baseline_id=baseline)
    b = start(e, headers=e.h(**key), action="generate", baseline_id=baseline)
    assert a.status_code == b.status_code == 202 and a.json()["id"] == b.json()["id"]
    other = start(e, headers=e.h(**{"Idempotency-Key": "another"}), action="generate", baseline_id=baseline)
    assert other.status_code == 409 and other.json()["code"] == "RUN_IN_PROGRESS"
    drain(e)
    assert count(e, "breakdown_runs") == 1 and len(tree(e)["suggestions"]) == 3


def test_a_step_another_execution_finished_meanwhile_is_not_stored_again(
    env, fake, owner_engine, monkeypatch
):
    e = env
    queued = start(e, action="generate", baseline_id=approved_baseline(e)).json()
    from app.modules import models as model_runs

    real = model_runs.run_typed

    def slow(*args, **kwargs):  # while this execution waits on the model, another one finishes the step
        # and adds the steps after it
        out = real(*args, **kwargs)
        with owner_engine.begin() as conn:
            steps = [{"key": "outline", "state": "done"}, {"key": "detail:s:x", "state": "todo"}]
            conn.execute(
                text("UPDATE breakdown_runs SET steps=CAST(:s AS jsonb) WHERE id=:r"),
                {"s": json.dumps(steps), "r": queued["id"]},
            )
        return out

    monkeypatch.setattr(model_runs, "run_typed", slow)
    worker.run_once("w", transports={}, schedule=False, tenant=e.tenant)
    assert count(e, "breakdown_suggestions") == 0  # its late answer is dropped, not stored a second time


def test_suggest_missing_tells_the_model_what_earlier_runs_already_proposed(env, fake):
    e = env
    baseline = approved_baseline(e)
    gen.run(e, action="generate", baseline_id=baseline)
    pending = {s["payload"]["title"] for s in tree(e)["suggestions"] if s["state"] == "pending"}
    assert pending
    gen.run(e, action="suggest_missing", baseline_id=baseline)
    existing = set(gen.sent(fake, "You break approved")[-1]["existing"])
    assert pending <= existing  # never proposed again
