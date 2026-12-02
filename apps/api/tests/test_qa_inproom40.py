"""Independent INPROOM-40 acceptance probes. Failures are retained as QA evidence."""

import json
import multiprocessing
import threading
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.config import get_settings
from app.db import get_engine, tenant_session
from app.main import create_app
from app.models import evaluation
from app.models.registry import get_models
from app.modules import model_budget as mb
from app.modules import model_capacity as mc
from tests import test_confluence_sources_integration as conf
from tests import test_eval_integration as ev
from tests import test_model_api_integration as api
from tests import test_model_budget_integration as budgets
from tests import test_model_capacity_integration as cap

env, e, fake, pair = conf.env, api.e, api.fake, api.pair
TASK = "knowledge.answer@1"
pytestmark = pytest.mark.integration


def test_ci_gate_rejects_a_report_for_an_obsolete_golden_set(tmp_path, monkeypatch):
    ev.passing_reports(tmp_path, monkeypatch, "model-0")
    (tmp_path / "prompts.lock.json").write_text("{}")
    golden = tmp_path / TASK / "golden.json"
    golden.write_text(golden.read_text() + "\n")
    assert evaluation.gate_problems(), "CI accepted a report for a different golden set"


def test_documented_baseline_is_exempt_from_the_ci_gate(tmp_path, monkeypatch):
    ev.copy_evals(tmp_path, monkeypatch)
    assert not list((tmp_path / "reports").glob("**/*.json"))
    assert evaluation.gate_problems() == []


def test_documented_invalid_route_is_rejected_on_use_rather_than_startup(e, fake, tmp_path, monkeypatch):
    ev.copy_evals(tmp_path, monkeypatch)
    monkeypatch.setenv("INPROOM_MODEL_ROUTES", json.dumps({TASK: ["m0"]}))
    get_settings.cache_clear()
    with TestClient(create_app()) as client:
        assert client.get("/readyz").status_code == 200
    response = api.ask(e)
    assert response.status_code == 503 and response.json()["code"] == "MODEL_NOT_CONFIGURED"
    assert fake.requests == []


@pytest.mark.parametrize("month", ["0000-01", "9999-12"])
def test_usage_month_boundaries_return_validation_errors(e, month, monkeypatch):
    monkeypatch.setattr(e.client._transport, "raise_server_exceptions", False)
    response = e.client.get(f"/v1/projects/{e.pid}/models/usage?month={month}", headers=e.h())
    assert response.status_code in (200, 422), response.text


def test_tenant_usage_includes_task_model_and_cost(e, fake):
    fake.script[:] = [api.answer(1)]
    assert api.ask(e).status_code == 200
    result = e.client.get("/v1/tenant/model-usage", headers=e.h())
    assert result.status_code == 200, result.text
    assert "lines" in result.json()["projects"][0], result.text


def test_busy_model_does_not_consume_the_fallback_budget(e, pair, monkeypatch):
    cap.limit(monkeypatch, 1, None)
    budgets.budget(e, 8000)  # fits one reservation, not two
    pair[1].script[:] = [api.answer(1)]
    model = get_models()[0]
    with mc.slot(model.ref, model.base_url, 20):
        response = api.ask(e)
    assert response.status_code == 200, response.text
    assert len(pair[0].requests) == 0 and len(pair[1].requests) == 1
    assert budgets.counters(e)[0] == (150, 0)


def test_ceiling_update_serializes_with_an_existing_reservation(e, monkeypatch):
    assert budgets.ceiling(e, 10000, 0).status_code == 200
    read, proceed = threading.Event(), threading.Event()
    original = mb.ceiling
    outcomes, updates = [], []

    def paused(conn, tenant):
        result = original(conn, tenant)
        if threading.current_thread().name == "qa-reserve":
            read.set()
            assert proceed.wait(10)
        return result

    monkeypatch.setattr(mb, "ceiling", paused)

    def reserve():
        try:
            with tenant_session(e.tenant) as conn:
                mb.reserve(conn, e.tenant, uuid.UUID(e.pid), 1000)
            outcomes.append("reserved")
        except mb.ModelBudgetExceeded:
            outcomes.append("denied")
        except Exception as exc:
            outcomes.append(repr(exc))

    thread = threading.Thread(target=reserve, name="qa-reserve")
    thread.start()
    update = None
    try:
        assert read.wait(10)
        update = threading.Thread(target=lambda: updates.append(budgets.ceiling(e, 100, 1).status_code))
        update.start()
        update.join(0.5)
        assert update.is_alive() and updates == []
    finally:
        proceed.set()
        thread.join(10)
        if update:
            update.join(10)
    assert outcomes == ["reserved"] and updates == [200]
    with pytest.raises(mb.ModelBudgetExceeded):
        with tenant_session(e.tenant) as conn:
            mb.reserve(conn, e.tenant, uuid.UUID(e.pid), 1000)


def test_a_real_process_killed_during_provider_io_keeps_its_reservation(e, fake, owner_engine):
    entered, release = threading.Event(), threading.Event()

    def blocked(body):
        entered.set()
        release.wait(15)
        return api.answer(1)["text"]

    fake.script[:] = [{"text": blocked}]

    def child():
        get_engine.cache_clear()
        api.ask(e)

    process = multiprocessing.get_context("fork").Process(target=child)
    process.start()
    try:
        assert entered.wait(10), "child did not reach the provider"
        process.kill()
        process.join(5)
        assert process.exitcode == -9
        (used, reserved), tenant = budgets.counters(e)
        assert used == 0 and reserved > 4000 and tenant == (0, reserved)
        calls = e.client.get(f"/v1/projects/{e.pid}/models/calls", headers=e.h()).json()
        assert len(calls["unfinished"]) == 1 and calls["items"] == []
        budgets.budget(e, reserved + 1)
        response = api.ask(e)
        assert response.status_code == 429 and len(fake.requests) == 1
    finally:
        release.set()
        if process.is_alive():
            process.kill()
        process.join(5)


def test_failed_call_exposes_its_versions(e, fake):
    fake.script[:] = [{"status": 429}]
    response = api.ask(e)
    assert response.status_code == 503
    assert response.json().get("versions"), response.text


def test_no_tenant_ceiling_overspend_across_projects(e, owner_engine):
    assert budgets.ceiling(e, 5000, 0).status_code == 200
    with owner_engine.connect() as conn:
        workspace = conn.execute(
            text("SELECT workspace_id FROM projects WHERE id=:p"), {"p": e.pid}
        ).scalar_one()
    response = e.client.post(
        f"/v1/workspaces/{workspace}/projects",
        json={"key": "OTHER", "name": "Other project"},
        headers=e.h(),
    )
    assert response.status_code == 201, response.text
    project_ids = [uuid.UUID(e.pid), uuid.UUID(response.json()["id"])]
    gate, outcomes = threading.Barrier(20), []

    def reserve(project_id):
        gate.wait(10)
        try:
            with tenant_session(e.tenant) as conn:
                mb.reserve(conn, e.tenant, project_id, 1000)
            outcomes.append("reserved")
        except mb.ModelBudgetExceeded:
            outcomes.append("denied")

    threads = [threading.Thread(target=reserve, args=(project_ids[i % 2],)) for i in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
    assert outcomes.count("reserved") == 5 and outcomes.count("denied") == 15
    project, tenant = budgets.counters(e)
    assert project[0] == 0 and 0 <= project[1] <= 5000 and tenant == (0, 5000)


def test_project_budget_update_during_attempt_recording_does_not_deadlock(e, fake, monkeypatch):
    """Exercise the complete attempt transaction, including its project foreign key."""
    budgets.budget(e, 20000)
    fake.script[:] = [api.answer(1)]
    reserved, updating, proceed = threading.Event(), threading.Event(), threading.Event()
    real_reserve, real_hold = mb.reserve, mb.hold_month
    calls, changes = [], []

    def paused_reserve(*args, **kwargs):
        result = real_reserve(*args, **kwargs)
        reserved.set()
        assert proceed.wait(10)
        return result

    def hold(conn, tenant, project_id=None):
        if project_id is not None:
            updating.set()  # settings already holds the project row
        return real_hold(conn, tenant, project_id)

    monkeypatch.setattr(mb, "reserve", paused_reserve)
    monkeypatch.setattr(mb, "hold_month", hold)
    monkeypatch.setattr(e.client._transport, "raise_server_exceptions", False)

    def change():
        current = e.client.get(f"/v1/projects/{e.pid}/settings", headers=e.h()).json()
        changes.append(
            e.client.put(
                f"/v1/projects/{e.pid}/settings",
                headers=e.h(**{"If-Match": f'"{current["version"]}"'}),
                json={"settings": {"model_budget": {"monthly_tokens": 15000}}},
            )
        )

    caller = threading.Thread(target=lambda: calls.append(api.ask(e)))
    changer = threading.Thread(target=change)
    caller.start()
    try:
        assert reserved.wait(10)
        changer.start()
        assert updating.wait(10)
    finally:
        proceed.set()
        caller.join(15)
        if changer.ident:
            changer.join(15)
    assert not caller.is_alive() and not changer.is_alive()
    assert [r.status_code for r in calls] == [200], [r.text for r in calls]
    assert [r.status_code for r in changes] == [200], [r.text for r in changes]
