"""INPROOM-255 (story INPROOM-40 AC 1, 2, 5, 6): routing per task, versions with every call, and attempts on
record before they are sent."""

import json

import pytest
from sqlalchemy import Column, MetaData, Table, text

from app.config import get_settings
from app.modules import models as models_module
from tests import test_confluence_sources_integration as conf
from tests import test_eval_integration as evals
from tests import test_model_api_integration as api
from tests import test_model_regions_integration as regions

pytestmark = pytest.mark.integration
env, e, fake, pair = conf.env, api.e, api.fake, api.pair
ask, answer, rows = api.ask, api.answer, api.rows
TASK = "knowledge.answer@1"
DOWN = {"status": 503}


@pytest.fixture(autouse=True)
def evaluated(tmp_path, monkeypatch):
    """The fakes' models have passing reports: routes may name them (INPROOM-257)."""
    evals.passing_reports(tmp_path, monkeypatch, "model-0", "model-1")


def routes(monkeypatch, value):
    monkeypatch.setenv("INPROOM_MODEL_ROUTES", value if isinstance(value, str) else json.dumps(value))
    get_settings.cache_clear()


def listing(e):
    return e.client.get(f"/v1/projects/{e.pid}/models", headers=e.h())


def started(e, owner_engine):
    with owner_engine.connect() as c:
        stmt = text("SELECT * FROM model_attempts WHERE tenant_id=:t ORDER BY id")
        return [dict(r) for r in c.execute(stmt, {"t": e.tenant}).mappings()]


def test_a_route_chooses_the_models_and_their_order(e, pair, monkeypatch, owner_engine):
    first, second = pair
    routes(monkeypatch, {TASK: ["m1", "m0"]})
    [info] = [t for t in listing(e).json()["tasks"] if t["name"] == TASK]
    assert info["route"] == ["m1", "m0"]
    second.script[:] = [DOWN]
    first.script[:] = [answer(1)]
    assert ask(e).json()["model"]["name"] == "m0"  # m1 first, then its fallback
    assert [r["model_name"] for r in rows(e, owner_engine)] == ["m1", "m0"]
    routes(monkeypatch, {TASK: ["m1"]})
    first.requests.clear()
    r = ask(e)
    assert (r.status_code, r.json()["code"]) == (503, "MODEL_OVERLOADED") and first.requests == []
    routes(monkeypatch, {TASK: ["m0"]})
    api.policy(e, "local_only")  # the route is still filtered by policy: m0 is cloud
    r = ask(e)
    assert (r.status_code, r.json()["code"]) == (403, "MODEL_POLICY_DENIED") and first.requests == []


@pytest.mark.parametrize(
    ("value", "says"),
    [
        ("[1]", "not valid"),
        ({"other.task@1": ["m0"]}, "unknown task"),
        ({TASK: ["m9"]}, "unknown model m9"),
        ({TASK: []}, "at least one"),
        ({TASK: ["m0", "m0"]}, "each once"),
    ],
)
def test_a_wrong_route_sends_nothing_and_says_why(e, fake, monkeypatch, value, says):
    routes(monkeypatch, value)
    for r in (ask(e), listing(e)):
        assert (r.status_code, r.json()["code"]) == (503, "MODEL_NOT_CONFIGURED") and says in r.json()[
            "detail"
        ]
    assert fake.requests == []


def test_every_attempt_records_what_it_ran_under(e, pair, monkeypatch, owner_engine):
    first, second = pair
    first.script[:] = [{"text": "not json"}, answer(1)]  # a repair: two attempts on m0
    body = ask(e).json()
    v = body["versions"]
    [info] = [t for t in listing(e).json()["tasks"] if t["name"] == TASK]
    assert (v["prompt_sha256"], v["route"]) == (info["prompt_sha256"], info["route_version"])
    assert (v["settings"], v["model_defaults"]) == (1, 0)
    columns = ("prompt_sha256", "route_version", "settings_version", "defaults_version")
    expected = (v["prompt_sha256"], v["route"], 1, 0)
    for table in (rows(e, owner_engine), started(e, owner_engine)):
        assert [(r["attempt"], *(r[c] for c in columns)) for r in table] == [(1, *expected), (2, *expected)]
    # each change shows: settings, tenant defaults, the route
    api.policy(e, "cloud_allowed")
    assert regions.set_default(e).status_code == 200
    routes(monkeypatch, {TASK: ["m1"]})
    second.script[:] = [answer(1)]
    v2 = ask(e).json()["versions"]
    assert (v2["settings"], v2["model_defaults"]) == (2, 1)
    assert v2["route"] != v["route"] and v2["prompt_sha256"] == v["prompt_sha256"]


def test_an_attempt_is_on_record_before_it_is_sent_and_a_lost_one_stays_visible(
    e, fake, monkeypatch, owner_engine
):
    seen = []

    def provider(body):
        seen.append(len(started(e, owner_engine)))
        return answer(1)["text"]

    fake.script[:] = [{"text": provider}]
    monkeypatch.setattr(models_module, "_record", lambda *a, **k: None)  # the process dies after the call
    assert ask(e).status_code == 200
    assert seen == [1]
    r = e.client.get(f"/v1/projects/{e.pid}/models/calls", headers=e.h()).json()
    assert r["items"] == [] and [(u["attempt"], u["model_name"]) for u in r["unfinished"]] == [(1, "m0")]


def test_an_attempt_that_cannot_be_put_on_record_is_not_sent(e, pair, monkeypatch):
    missing = Table("no_such_table", MetaData(), *[Column(c.name) for c in models_module.model_attempts.c])
    monkeypatch.setattr(models_module, "model_attempts", missing)
    r = ask(e)
    assert (r.status_code, r.json()["code"], r.json()["retryable"]) == (503, "MODEL_LEDGER_UNAVAILABLE", True)
    assert pair[0].requests == [] and pair[1].requests == []  # and no fallback
