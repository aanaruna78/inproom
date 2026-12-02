"""INPROOM-256 (story INPROOM-40 AC 3, 4, 5, 8): token budgets, reserved before each attempt is sent."""

import json
import threading
import uuid

import pytest

from app.config import get_settings
from app.db import tenant_session
from app.models.registry import get_models
from app.modules import model_budget as mb
from app.modules import model_capacity as mc
from app.modules import models as models_module
from tests import test_confluence_sources_integration as conf
from tests import test_model_api_integration as api
from tests import test_model_capacity_integration as cap

pytestmark = pytest.mark.integration
env, e, fake, pair = conf.env, api.e, api.fake, api.pair
ask, answer, rows = api.ask, api.answer, api.rows
CEILING = "/v1/tenant/model-budget"
USED = 150  # what the OpenAI fake reports: 120 input + 30 output


def budget(e, tokens, **body):
    current = e.client.get(f"/v1/projects/{e.pid}/settings", headers=e.h()).json()
    h = e.h(**{"If-Match": f'"{current["version"]}"'})
    settings = {"model_budget": {"monthly_tokens": tokens}} | body
    r = e.client.put(f"/v1/projects/{e.pid}/settings", json={"settings": settings}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()["settings"]


def ceiling(e, tokens, version, **headers):
    h = e.h(**headers) | {"If-Match": f'"{version}"'}
    return e.client.put(CEILING, json={"monthly_tokens": tokens}, headers=h)


def usage(e):
    return e.client.get(f"/v1/projects/{e.pid}/models/usage", headers=e.h()).json()


def counters(e):
    u = usage(e)
    return (u["project"]["used"], u["project"]["reserved"]), (u["tenant"]["used"], u["tenant"]["reserved"])


def test_what_an_attempt_costs():
    for args, cost in (
        ((900, False, 10, 10), 0),  # never sent
        ((900, True, 120, 30), 150),  # as reported
        ((900, True, None, 30), 900),  # not fully reported: all of the reservation
        ((900, True, 120, None), 900),
        ((900, True, 0, 0), 0),
    ):
        assert mb.charge(*args) == cost, args


def test_a_call_is_charged_what_it_used_and_shown_with_its_price(e, fake, monkeypatch, owner_engine):
    entries = json.loads(get_settings().models)
    entries[0]["price"] = {"input_per_mtok": 3.0, "output_per_mtok": 15.0}
    monkeypatch.setenv("INPROOM_MODELS", json.dumps(entries))
    get_settings.cache_clear()
    get_models.cache_clear()
    fake.script[:] = [answer(1)]
    assert counters(e) == ((0, 0), (0, 0))
    body = ask(e).json()
    assert body["versions"]["budget"] == 0
    assert counters(e) == ((USED, 0), (USED, 0))
    [row] = rows(e, owner_engine)
    # its most: the input estimate plus the task's whole output limit (4000)
    assert row["charged_tokens"] == USED and row["reserved_tokens"] > 4000 + USED
    [line] = usage(e)["lines"]
    assert (line["model"], line["attempts"], line["charged_tokens"], line["unreported"]) == ("m0", 1, USED, 0)
    assert (line["estimated_cost"], line["currency"]) == (0.00081, "USD")  # 120 * 3 + 30 * 15, per million
    key = uuid.uuid4().hex
    ask(e, key=key)
    ask(e, key=key)  # a replay spends nothing
    assert counters(e)[0] == (2 * USED, 0)


def test_a_call_over_a_limit_sends_nothing_and_says_which(e, fake, owner_engine):
    fake.script[:] = [answer(1)]
    budget(e, 100)
    r = ask(e)
    assert (r.status_code, r.json()["code"], r.json()["retryable"]) == (429, "MODEL_BUDGET_EXCEEDED", False)
    assert "project's monthly budget of 100 tokens has 100 left" in r.json()["detail"]
    assert 0 < int(r.headers["Retry-After"]) <= 31 * 86400
    assert fake.requests == [] and counters(e) == ((0, 0), (0, 0))
    assert (
        e.q(
            "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND outcome='DENIED' "
            "AND action='model.task.run'"
        )
        == 1
    )
    budget(e, None)
    assert ceiling(e, 100, 0).status_code == 200
    r = ask(e)
    assert (r.status_code, r.json()["code"]) == (429, "MODEL_BUDGET_EXCEEDED")
    assert "tenant's monthly ceiling" in r.json()["detail"] and fake.requests == []
    assert ceiling(e, 1_000_000, 1).status_code == 200
    assert ask(e).status_code == 200
    assert ask(e).json()["versions"]["budget"] == 2


def test_settings_that_do_not_send_the_budget_keep_it(e):
    assert budget(e, 5000)["model_budget"]["monthly_tokens"] == 5000
    current = e.client.get(f"/v1/projects/{e.pid}/settings", headers=e.h()).json()
    h = e.h(**{"If-Match": f'"{current["version"]}"'})
    r = e.client.put(
        f"/v1/projects/{e.pid}/settings", json={"settings": {"write_mode": "draft_only"}}, headers=h
    )
    assert r.json()["settings"]["model_budget"]["monthly_tokens"] == 5000


def test_a_repair_and_a_fallback_are_each_charged_and_a_skipped_model_is_not(
    e, pair, monkeypatch, owner_engine
):
    first, second = pair
    cap.limit(monkeypatch, 1, None)
    first.script[:] = [{"text": "not json"}, answer(1)]
    ask(e)
    assert [r["charged_tokens"] for r in rows(e, owner_engine)] == [USED, USED]
    m = get_models()[0]
    second.script[:] = [answer(1)]
    with mc.slot(m.ref, m.base_url, 20):  # m0 is full: skipped, never sent
        assert ask(e).json()["model"]["name"] == "m1"
    skipped, answered = rows(e, owner_engine)[-2:]
    assert (skipped["outcome"], skipped["charged_tokens"]) == ("MODEL_BUSY", 0)
    assert answered["charged_tokens"] == USED  # the Anthropic fake: 15 + 100 cached + 5 cache writes, 30 out
    assert counters(e)[0] == (3 * USED, 0)


def test_unreported_usage_and_a_lost_attempt_stay_spent(e, fake, monkeypatch, owner_engine):
    fake.script[:] = [{**answer(1), "usage": False}]
    ask(e)
    [row] = rows(e, owner_engine)
    assert row["charged_tokens"] == row["reserved_tokens"] and counters(e)[0] == (row["reserved_tokens"], 0)
    assert usage(e)["lines"][0]["unreported"] == 1
    spent = row["reserved_tokens"]
    fake.script[:] = [answer(1)]
    monkeypatch.setattr(models_module, "_record", lambda *a, **k: None)  # the process dies after the call
    ask(e)
    (used, reserved), _ = counters(e)
    assert used == spent and reserved > 0
    calls = e.client.get(f"/v1/projects/{e.pid}/models/calls", headers=e.h()).json()
    assert [u["reserved_tokens"] for u in calls["unfinished"]] == [reserved]
    budget(e, used + reserved + 10)  # what the lost attempt holds is not given back
    monkeypatch.undo()
    api.configure(monkeypatch, fake)
    r = ask(e)
    assert (r.status_code, r.json()["code"]) == (429, "MODEL_BUDGET_EXCEEDED")


def test_concurrent_reservations_never_pass_a_limit_together(e):
    budget(e, 5000)
    gate, won, lost = threading.Barrier(20), [], []

    def one():
        gate.wait(10)
        try:
            with tenant_session(e.tenant) as conn:
                mb.reserve(conn, e.tenant, uuid.UUID(e.pid), 1000)
            won.append(1)
        except mb.ModelBudgetExceeded:
            lost.append(1)

    work = [threading.Thread(target=one) for _ in range(20)]
    [t.start() for t in work]
    [t.join() for t in work]
    assert (len(won), len(lost)) == (5, 15)
    assert counters(e) == ((0, 5000), (0, 5000))


def test_only_tenant_admins_set_the_ceiling_and_see_every_project(e):
    project_admin = api.member(e, "pam", "project_admin")
    r = ceiling(e, 10, 0, user="pam", roles=())
    assert r.status_code == 403
    assert e.client.get("/v1/tenant/model-usage", headers=project_admin).status_code == 403
    assert ceiling(e, 10, 0).status_code == 200
    assert ceiling(e, 20, 0).status_code == 412  # stale
    got = e.client.get(CEILING, headers=project_admin)
    assert (got.json()["monthly_tokens"], got.headers["ETag"]) == (10, '"1"')
    assert e.client.get("/v1/tenant/model-usage?month=2026-13", headers=e.h()).status_code == 422
    listed = e.client.get("/v1/tenant/model-usage", headers=e.h()).json()
    assert listed["tenant"]["limit"] == 10 and listed["projects"] == []
    assert (
        e.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='tenant.model_budget.update'")
        == 1
    )


def test_the_run_log_line_says_what_was_charged_and_what_it_ran_under(e, fake, caplog):
    fake.script[:] = [answer(1)]
    with caplog.at_level("INFO", logger="app.modules.models"):
        body = ask(e).json()
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("model task project=")]
    logged = json.loads(line.split(" ", 3)[3])
    assert logged["charged"] == USED and logged["route"] == body["versions"]["route"]
    assert logged["prompt"] == body["versions"]["prompt_sha256"][:12]


# ---------------------------------------------------------------- QA findings on INPROOM-40


def test_a_skipped_busy_model_gives_its_reservation_back_to_the_fallback(e, pair, monkeypatch):
    """INPROOM-259: a budget that fits one call still pays for the fallback of a full model."""
    cap.limit(monkeypatch, 1, None)
    budget(e, 8000)  # fits one reservation, not two
    pair[1].script[:] = [answer(1)]
    m = get_models()[0]
    with mc.slot(m.ref, m.base_url, 20):
        r = ask(e)
    assert r.status_code == 200, r.text
    assert pair[0].requests == [] and len(pair[1].requests) == 1
    assert counters(e)[0] == (USED, 0)


def _paused(monkeypatch, module, name, thread):
    """Pause `module.name` once it has run, in the thread called `thread` (None: the first call, whatever
    thread: requests run on the test client's worker threads); returns (reached, go)."""
    reached, go, real = threading.Event(), threading.Event(), getattr(module, name)

    def wrapper(*a, **k):
        out = real(*a, **k)
        if (thread is None and not reached.is_set()) or threading.current_thread().name == thread:
            reached.set()
            assert go.wait(10)
        return out

    monkeypatch.setattr(module, name, wrapper)
    return reached, go


def _in_thread(name, fn, out):
    def run():
        try:
            out.append(fn())
        except mb.ModelBudgetExceeded:
            out.append("denied")

    t = threading.Thread(target=run, name=name)
    t.start()
    return t


def _reserve(e, tokens=1000):
    with tenant_session(e.tenant) as conn:
        mb.reserve(conn, e.tenant, uuid.UUID(e.pid), tokens)
    return "reserved"


def test_a_ceiling_change_waits_for_a_reservation_in_progress(e, monkeypatch):
    """INPROOM-261: the reservation holds the tenant's row; the change commits after it."""
    assert ceiling(e, 10_000, 0).status_code == 200
    reached, go = _paused(monkeypatch, mb, "ceiling", "reserving")
    got, put = [], []
    t1 = _in_thread("reserving", lambda: _reserve(e), got)
    assert reached.wait(10)
    t2 = _in_thread("changing", lambda: ceiling(e, 100, 1).status_code, put)
    t2.join(1)
    assert t2.is_alive() and put == []  # waits for the reservation
    go.set()
    t1.join(10)
    t2.join(10)
    assert (got, put) == (["reserved"], [200])
    assert _in_thread("after", lambda: _reserve(e), got).join(10) is None and got[-1] == "denied"


@pytest.mark.parametrize("limit", ["ceiling", "project budget"])
def test_a_reservation_during_a_limit_change_sees_the_new_limit(e, monkeypatch, limit):
    """INPROOM-261: a reservation that starts while a limit is being lowered waits, then sees it."""
    if limit == "ceiling":
        assert ceiling(e, 10_000, 0).status_code == 200
        reached, go = _paused(monkeypatch, mb, "hold_month", None)
        change = lambda: ceiling(e, 100, 1).status_code  # noqa: E731
    else:
        budget(e, 10_000)
        reached, go = _paused(monkeypatch, mb, "hold_month", None)
        change = lambda: budget(e, 100) and 200  # noqa: E731
    put, got = [], []
    t1 = _in_thread("changing", change, put)
    assert reached.wait(10)
    t2 = _in_thread("reserving", lambda: _reserve(e), got)
    t2.join(1)
    assert t2.is_alive()  # waits for the change
    go.set()
    t1.join(10)
    t2.join(10)
    assert (put, got) == ([200], ["denied"])
    assert counters(e) == ((0, 0), (0, 0))


@pytest.mark.parametrize(
    ("month", "status"), [("0000-01", 422), ("9999-12", 422), ("1999-12", 422), ("2099-12", 200)]
)
def test_usage_months_outside_the_range_are_refused_not_failed(e, month, status):
    """INPROOM-262."""
    for url in (f"/v1/projects/{e.pid}/models/usage?month={month}", f"/v1/tenant/model-usage?month={month}"):
        assert e.client.get(url, headers=e.h()).status_code == status, url


def test_tenant_usage_has_each_projects_lines_and_costs(e, fake, monkeypatch):
    """INPROOM-263."""
    entries = json.loads(get_settings().models)
    entries[0]["price"] = {"input_per_mtok": 3.0, "output_per_mtok": 15.0}
    monkeypatch.setenv("INPROOM_MODELS", json.dumps(entries))
    get_settings.cache_clear()
    get_models.cache_clear()
    fake.script[:] = [answer(1)]
    ask(e)
    [project] = e.client.get("/v1/tenant/model-usage", headers=e.h()).json()["projects"]
    [line] = project["lines"]
    assert (line["task"], line["model"], line["charged_tokens"], line["estimated_cost"]) == (
        "knowledge.answer@1",
        "m0",
        USED,
        0.00081,
    )


def test_a_failed_call_says_what_it_ran_under(e, fake):
    """INPROOM-264: a provider failure and a refusal by policy both carry the versions."""
    fake.script[:] = [{"status": 429}]
    r = ask(e)
    assert r.status_code == 503 and r.json()["versions"]["prompt_sha256"]
    api.policy(e, "local_only")  # the fake is a cloud model
    r = ask(e)
    assert (r.status_code, r.json()["code"]) == (403, "MODEL_POLICY_DENIED")
    assert r.json()["versions"]["settings"] == 2


@pytest.mark.parametrize("first", ["the call", "the budget change"])
def test_a_budget_change_and_a_call_being_recorded_never_deadlock(e, fake, monkeypatch, first):
    """INPROOM-265: whichever starts first, both finish: one lock order (project row, then usage rows)."""
    budget(e, 20_000)
    fake.script[:] = [answer(1)]
    monkeypatch.setattr(e.client._transport, "raise_server_exceptions", False)
    target = (mb, "reserve") if first == "the call" else (mb, "hold_month")
    reached, go = _paused(monkeypatch, *target, None)
    calls, changes = [], []
    caller = threading.Thread(target=lambda: calls.append(ask(e).status_code))
    changer = threading.Thread(target=lambda: changes.append(budget(e, 15_000) and 200))
    one, other = (caller, changer) if first == "the call" else (changer, caller)
    one.start()
    assert reached.wait(10)
    other.start()
    other.join(1)  # it gets as far as it can
    go.set()
    for t in (caller, changer):
        t.join(15)
    assert (calls, changes) == ([200], [200])
