"""INPROOM-251 (story INPROOM-39 AC 5, 6, 7): capacity and outages, shared by all API processes."""

import json
import subprocess
import sys
import threading
import time

import pytest
from sqlalchemy import text

from app.config import get_settings
from app.db import get_engine, tenant_session
from app.models.contract import ModelBusy, ModelRateLimited, ModelTimeout, ModelUnavailable
from app.models.registry import get_models
from app.modules import model_capacity as mc
from app.modules import models as models_module
from tests import test_confluence_sources_integration as conf
from tests import test_model_api_integration as api
from tests import test_model_broker_integration as broker

pytestmark = pytest.mark.integration
env, e, fake, pair = conf.env, api.e, api.fake, api.pair
ask, answer, rows = api.ask, api.answer, api.rows
HOLD = """
import time
from app.models.registry import get_models
from app.modules import model_capacity as mc

m = get_models()[0]
with mc.slot(m.ref, m.base_url, 20):
    print("held", flush=True)
    time.sleep(60)
"""


@pytest.fixture(autouse=True)
def database(owner_engine):
    """Selects the test database also for tests that make no request."""


def limit(monkeypatch, *limits):
    entries = json.loads(get_settings().models)
    for entry, n in zip(entries, limits, strict=True):
        entry["max_concurrent"] = n
    monkeypatch.setenv("INPROOM_MODELS", json.dumps(entries))
    get_settings.cache_clear()
    get_models.cache_clear()


def first():
    m = get_models()[0]
    return m.ref, m.base_url


def state(e):
    r = e.client.get(f"/v1/projects/{e.pid}/models", headers=e.h())
    return [m["state"] for m in r.json()["models"]]


def sql(statement):
    with get_engine().begin() as conn:
        return conn.execute(text(statement), {"m": mc.key(*first())})


def fail(times, error=ModelUnavailable, timeout=20):
    for _ in range(times):
        with pytest.raises(error), mc.slot(*first(), timeout):
            raise error("x")


def test_the_limit_holds_across_processes_and_a_killed_one_frees_its_slot(e, pair, monkeypatch):
    limit(monkeypatch, 2, None)
    hold = [sys.executable, "-c", HOLD]
    work = [subprocess.Popen(hold, stdout=subprocess.PIPE, text=True) for _ in range(2)]
    try:
        assert [p.stdout.readline().strip() for p in work] == ["held", "held"]
        with pytest.raises(ModelBusy), mc.slot(*first(), 20):
            pass
        assert state(e) == ["busy", "ready"]
        for p in work:
            p.kill()
            p.wait()
        with pytest.raises(ModelBusy), mc.slot(*first(), 20):
            pass  # killed, so the leases are still there ...
        assert sql("SELECT count(*) FROM model_slots WHERE model=:m").scalar() == 2
        sql("UPDATE model_slots SET expires_at = now() WHERE model=:m")  # ... until they expire
        with mc.slot(*first(), 20):
            assert state(e) == ["ready", "ready"]
    finally:
        for p in work:
            p.kill()
    assert sql("SELECT count(*) FROM model_slots WHERE model=:m").scalar() == 0


def test_many_callers_at_once_never_exceed_the_limit(fake, monkeypatch):
    limit(monkeypatch, 3)
    inside, most, refused, lock = [0], [0], [0], threading.Lock()
    gate = threading.Barrier(12)

    def call():
        gate.wait(10)
        try:
            with mc.slot(*first(), 20):
                with lock:
                    inside[0] += 1
                    most[0] = max(most[0], inside[0])
                time.sleep(0.3)
                with lock:
                    inside[0] -= 1
        except ModelBusy:
            with lock:
                refused[0] += 1

    work = [threading.Thread(target=call) for _ in range(12)]
    [t.start() for t in work]
    [t.join() for t in work]
    assert (most[0], refused[0]) == (3, 9)


def test_a_full_model_falls_back_only_to_what_the_project_may_use(e, pair, monkeypatch, owner_engine):
    limit(monkeypatch, 1, 1)
    for server in pair:
        server.script[:] = [answer(1)]
    with mc.slot(*first(), 20):
        assert ask(e).json()["model"]["name"] == "m1"
        assert [r["outcome"] for r in rows(e, owner_engine)] == ["MODEL_BUSY", "SUCCEEDED"]
        broker.grant(e, broker.store(e, pair[0]), "m0")  # m1 is not granted: not a way out
        r = ask(e)
        assert (r.status_code, r.json()["code"], r.json()["retryable"]) == (503, "MODEL_BUSY", True)
        assert r.headers["Retry-After"] == "10"
    assert pair[0].requests[1:] == [] and len(pair[1].requests) == 1
    assert (
        broker.key_row(e, e.client.get("/v1/model-keys", headers=e.h()).json()[0]["id"])["last_used_at"]
        is None
    )
    assert ask(e).json()["model"]["name"] == "m0"  # free again


def test_an_outage_is_skipped_tried_once_and_recovers(e, pair):
    down, other = pair
    down.script[:] = [{"status": 503}]
    other.script[:] = [answer(1)]
    for _ in range(6):
        assert ask(e).json()["model"]["name"] == "m1"
    assert len(down.requests) == 5 and state(e) == ["down", "ready"]  # the sixth did not try it
    sql("UPDATE model_health SET down_until = now() WHERE model=:m")  # the 30 seconds have passed
    with mc.slot(*first(), 20):  # one caller tries it ...
        with pytest.raises(ModelUnavailable), mc.slot(*first(), 20):
            pass  # ... and the others keep skipping it meanwhile
    down.script[:] = [answer(1)]
    assert ask(e).json()["model"]["name"] == "m0" and state(e) == ["ready", "ready"]


COOLED = "UPDATE model_health SET down_until = now() WHERE model=:m"


def skipped():
    with pytest.raises(ModelUnavailable, match="skipped"), mc.slot(*first(), 20):
        pass


@pytest.mark.parametrize("result", ["ok", "failed", "neutral"])
def test_one_probe_for_as_long_as_it_lasts(e, pair, result):
    """INPROOM-254: the probe outlives the 30 seconds that its start set."""
    fail(5)
    sql(COOLED)
    error = {"failed": ModelUnavailable, "neutral": ModelRateLimited}.get(result)
    try:
        with mc.slot(*first(), 60):
            sql(COOLED)  # more than 30 seconds later
            skipped()
            skipped()
            assert state(e) == ["down", "ready"]
            m = get_models()[1]
            with mc.slot(m.ref, m.base_url, 20):
                pass  # another model is not affected
            if error:
                raise error("x")
    except (ModelUnavailable, ModelRateLimited):
        assert error
    if result == "failed":
        skipped()  # in cooldown again
        sql(COOLED)
    with mc.slot(*first(), 20):
        pass  # the gate is free
    assert state(e) == ["ready", "ready"]
    assert sql("SELECT count(*) FROM model_health WHERE model=:m").scalar() == 0


def test_a_dead_probe_frees_the_gate_and_its_late_result_does_not_count(fake):
    fail(5)
    sql(COOLED)
    dead, probe = mc.slot(*first(), 20), mc.slot(*first(), 20)
    dead.__enter__()
    sql(COOLED)
    skipped()
    sql("UPDATE model_slots SET expires_at = now() WHERE model=:m")
    probe.__enter__()  # the next caller probes
    dead.__exit__(None, None, None)  # "it works", but its lease is over and another probe is running
    sql(COOLED)
    skipped()
    probe.__exit__(None, None, None)
    with mc.slot(*first(), 20):
        pass


def test_an_expired_probe_is_over_before_anyone_calls_again(e, fake):
    older, dead = mc.slot(*first(), 20), mc.slot(*first(), 20)
    older.__enter__()
    fail(5)
    sql(COOLED)
    dead.__enter__()
    sql(COOLED)
    sql(
        "UPDATE model_slots SET expires_at = now() "
        "WHERE lease = (SELECT probe FROM model_health WHERE model=:m)"
    )
    assert state(e) == ["ready"]  # its row is still there
    older.__exit__(None, None, None)  # no probe is running, so this result counts
    assert sql("SELECT count(*) FROM model_health WHERE model=:m").scalar() == 0


@pytest.mark.parametrize("error", [None, ModelUnavailable("x")])
def test_a_call_from_before_the_outage_does_not_decide_the_probe(fake, error):
    older, probe = mc.slot(*first(), 20), mc.slot(*first(), 20)
    older.__enter__()
    fail(5)
    sql(COOLED)
    probe.__enter__()
    assert not older.__exit__(type(error) if error else None, error, None)
    sql(COOLED)
    skipped()
    probe.__exit__(None, None, None)
    with mc.slot(*first(), 20):
        pass


def test_many_callers_after_the_cooldown_start_one_probe(fake):
    fail(5)
    sql(COOLED)
    gate, end, entered, refused = threading.Barrier(8), threading.Event(), [], []

    def call():
        gate.wait(10)
        try:
            with mc.slot(*first(), 20):
                entered.append(1)
                end.wait(10)
        except ModelUnavailable:
            refused.append(1)
            if len(refused) == 7:
                end.set()

    work = [threading.Thread(target=call) for _ in range(8)]
    [t.start() for t in work]
    [t.join() for t in work]
    assert (len(entered), len(refused)) == (1, 7)


def test_a_failed_try_keeps_it_down(fake):
    fail(5)
    sql("UPDATE model_health SET down_until = now() WHERE model=:m")
    fail(1)
    with pytest.raises(ModelUnavailable, match="skipped"), mc.slot(*first(), 20):
        pass


def test_what_counts_as_an_outage(fake):
    fail(4)
    with mc.slot(*first(), 20):
        pass  # a success in between starts the count again
    fail(4)
    fail(3, ModelRateLimited)  # it answered
    fail(3, ModelTimeout, timeout=2)  # it was given too little time
    with pytest.raises(ValueError), mc.slot(*first(), 20):
        raise ValueError  # our own bug
    with mc.slot(*first(), 20):
        pass
    fail(4)
    fail(1, ModelTimeout)
    with pytest.raises(ModelUnavailable, match="skipped"), mc.slot(*first(), 20):
        pass


def test_every_allowed_model_down_is_a_retryable_error(e, fake):
    fail(5)
    r = ask(e)
    assert (r.status_code, r.json()["code"], r.headers["Retry-After"]) == (503, "MODEL_UNAVAILABLE", "10")
    assert fake.requests == []


def test_without_the_slot_table_nothing_is_sent(e, fake, monkeypatch):
    fake.script[:] = [answer(1)]
    monkeypatch.setattr(mc, "_call", lambda *a, **k: 1 / 0)
    monkeypatch.setattr(models_module.model_capacity, "states", lambda: {})
    assert ask(e).status_code == 503 and fake.requests == []


def test_a_failed_release_does_not_lose_the_answer(e, fake, monkeypatch):
    fake.script[:] = [answer(1)]
    real = mc._call

    def only_acquire(statement, **kw):
        return real(statement, **kw) if "acquire" in statement else 1 / 0

    monkeypatch.setattr(mc, "_call", only_acquire)
    assert ask(e).status_code == 200


def test_the_application_reaches_the_tables_only_through_the_functions(e):
    for statement in (
        "SELECT * FROM model_slots",
        "DELETE FROM model_health",
        "UPDATE model_slots SET model='x'",
    ):
        with pytest.raises(Exception, match="permission denied"), tenant_session(e.tenant) as conn:
            conn.execute(text(statement))
