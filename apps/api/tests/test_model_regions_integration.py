"""INPROOM-250 (story INPROOM-39 AC 1-4, 8): regions, the tenant default, and the one rule."""

import json

import pytest

from app.config import get_settings
from app.content import embed as embed_job
from app.models.policy import Effective, refusal
from app.models.registry import get_models
from tests import test_confluence_sources_integration as conf
from tests import test_embed_policy_integration as ep
from tests import test_model_api_integration as api

pytestmark = pytest.mark.integration
env, e, pair = conf.env, api.e, api.pair
configure, remote = ep.configure, ep.remote
ask, answer, rows = api.ask, api.answer, api.rows
DEFAULTS = "/v1/tenant/model-defaults"


def label(monkeypatch, *regions):
    entries = json.loads(get_settings().models)
    for entry, region in zip(entries, regions, strict=True):
        entry["region"] = region
    monkeypatch.setenv("INPROOM_MODELS", json.dumps(entries))
    get_settings.cache_clear()
    get_models.cache_clear()


def save(e, **settings):
    url = f"/v1/projects/{e.pid}/settings"
    current = e.client.get(url, headers=e.h()).json()
    h = e.h(**{"If-Match": f'"{current["version"]}"'})
    r = e.client.put(url, json={"settings": settings}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()["settings"]


def set_default(e, policy="cloud_allowed", regions=(), version=0, **headers):
    h = e.h(**headers) | {"If-Match": f'"{version}"'}
    return e.client.put(DEFAULTS, json={"policy": policy, "regions": list(regions)}, headers=h)


def models(e):
    r = e.client.get(f"/v1/projects/{e.pid}/models", headers=e.h()).json()
    return r, {m["name"]: (m["allowed"], m["reason"], m["region"]) for m in r["models"]}


def test_the_rule():
    for effective, location, region, expected in (
        ("cloud_allowed", "cloud", None, None),
        ("local_only", "cloud", "eu", "policy"),
        ("unknown", "local", "eu", "policy"),
        (Effective("cloud_allowed", ("eu",)), "cloud", "eu", None),
        (Effective("cloud_allowed", ("eu", "us")), "cloud", "us", None),
        (Effective("cloud_allowed", ("eu",)), "cloud", "us", "region"),
        (Effective("cloud_allowed", ("eu",)), "cloud", None, "region"),  # no label is no way around it
        (Effective("local_only", ("eu",)), "local", None, "region"),  # nor is being on-site
        (Effective("local_only", ("eu",)), "cloud", "eu", "policy"),  # both must allow it
        (Effective("local_only", ("eu",)), "local", "eu", None),
    ):
        assert refusal(effective, location, region) == expected, (effective, location, region)


def test_a_task_and_its_fallback_stay_in_the_projects_regions(e, pair, monkeypatch, owner_engine):
    eu, us = pair
    label(monkeypatch, "eu", "us")
    for server in pair:
        server.script[:] = [answer(1)]
    save(e, model_regions=["us"])
    assert ask(e).json()["model"]["name"] == "m1" and eu.requests == []
    assert rows(e, owner_engine)[0]["region"] == "us"
    us.script[:] = [{"status": 503}]
    assert ask(e).json()["code"] == "MODEL_OVERLOADED" and eu.requests == []  # never a fallback outside
    assert models(e)[1] == {"m0": (False, "region", "eu"), "m1": (True, None, "us")}
    save(e, model_regions=["ap"])
    us.requests.clear()
    r = ask(e)
    assert (r.status_code, r.json()["code"]) == (403, "MODEL_POLICY_DENIED") and "region" in r.json()[
        "detail"
    ]
    label(monkeypatch, None, None)
    save(e, model_regions=["us"])
    assert ask(e).json()["code"] == "MODEL_POLICY_DENIED"  # unlabelled
    assert eu.requests == us.requests == []
    denied = "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND outcome='DENIED' AND action=:a"
    assert e.q(denied, a="model.task.run") == 2


@pytest.mark.parametrize("change", ["project", "policy", "tenant"])
def test_a_change_during_a_run_applies_to_the_next_attempt(e, pair, monkeypatch, change):
    eu, _ = pair
    label(monkeypatch, "eu", "us")

    def restrict(body):
        if change == "project":
            save(e, model_regions=["us"])
        elif change == "policy":
            save(e, model_policy="local_only")
        else:
            assert set_default(e, "local_only").status_code == 200
        return "not json"

    eu.script[:] = [{"text": restrict}, answer(1)]
    assert ask(e).json()["code"] == "MODEL_POLICY_DENIED"
    assert len(eu.requests) == 1


def test_the_tenant_default(e, pair):
    cloud, local = pair
    for server in pair:
        server.script[:] = [answer(1)]
    got = e.client.get(DEFAULTS, headers=e.h(user="bob", roles=()))
    assert (got.json()["policy"], got.json()["regions"], got.headers["ETag"]) == ("cloud_allowed", [], '"0"')
    assert ask(e).json()["model"]["name"] == "m0"  # nothing changes until it is set
    first = set_default(e, "local_only")
    assert (first.status_code, first.json()["version"], first.headers["ETag"]) == (200, 1, '"1"')
    assert ask(e).json()["model"]["name"] == "m1"
    listed = models(e)[0]
    assert (listed["model_policy"], listed["effective_policy"]) == ("tenant_default", "local_only")
    api.policy(e, "cloud_allowed")  # a default, not a ceiling
    assert ask(e).json()["model"]["name"] == "m0"
    api.policy(e, "tenant_default")
    assert set_default(e, "cloud_allowed", version=1).status_code == 200
    assert ask(e).json()["model"]["name"] == "m0"
    # access, concurrency, validation
    denied = set_default(e, version=2, user="bob", roles=())
    assert (denied.status_code, denied.json()["required_permission"]) == (403, "tenant.model_policy.manage")
    assert set_default(e, "local_only", version=1).status_code == 412
    assert e.client.put(DEFAULTS, json={"policy": "local_only"}, headers=e.h()).status_code == 428
    for bad in ({"policy": "tenant_default"}, {"policy": "local_only", "regions": ["EU West"]}, {}):
        r = e.client.put(DEFAULTS, json=bad, headers=e.h() | {"If-Match": '"2"'})
        assert r.status_code == 422, bad
    assert set_default(e, "cloud_allowed", version=2).json()["version"] == 2  # no change, no new version
    reasons = (
        "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='tenant.model_defaults.update' "
    )
    assert e.q(reasons + "AND reason LIKE 'policy %'") == 2


def test_project_regions_replace_the_tenants(e, pair, monkeypatch):
    label(monkeypatch, "eu", "us")
    assert set_default(e, regions=["us", "us"]).json()["regions"] == ["us"]
    assert models(e)[0]["effective_regions"] == ["us"]
    for value, expected in ((["eu"], ["eu"]), ([], []), (None, ["us"])):
        save(e, model_regions=value)
        assert models(e)[0]["effective_regions"] == expected


def test_a_client_that_does_not_know_regions_cannot_lift_them(e):
    save(e, model_regions=["us", "eu", "eu"])
    assert save(e, write_mode="draft_only")["model_regions"] == ["eu", "us"]
    assert save(e, model_regions=None)["model_regions"] is None  # said explicitly
    r = e.client.get(f"/v1/projects/{e.pid}/settings", headers=e.h()).json()
    h = e.h(**{"If-Match": f'"{r["version"]}"'})
    for bad in (["EU"], ["a b"], [""], "eu", ["x" * 31]):
        body = {"settings": {"model_regions": bad}}
        assert e.client.put(f"/v1/projects/{e.pid}/settings", json=body, headers=h).status_code == 422


# ---------------------------------------------------------------- the embedder


def test_regions_cover_indexing_search_and_lifting_them(env, remote, configure):
    configure(embedding_region="us")
    save(env, model_regions=["eu"])
    ep.documents(env)
    ep.drain(env)
    base = f"/v1/projects/{env.pid}/knowledge"
    post = lambda path, **body: env.client.post(f"{base}/{path}", json=body, headers=env.h())  # noqa: E731
    assert post("search", query="heron").json()["code"] == "EMBEDDING_POLICY_DENIED"
    assert post("retrieve", query="heron").json()["degraded_reason"] == "policy"
    assert remote.sent == [] and ep.queued(env) == 0
    save(env, model_regions=["us"])
    assert ep.queued(env) == 1
    ep.drain(env)
    assert len(remote.sent) == 3
    configure(embedding_region="")  # the label is taken away: refused again
    assert post("search", query="heron").json()["code"] == "EMBEDDING_POLICY_DENIED"
    configure(embedding_provider="local")  # built in: nothing leaves the process
    assert post("search", query="heron").status_code == 200


def test_a_tenant_default_restricts_and_then_frees_the_index(env, remote):
    assert set_default(env, "local_only").status_code == 200
    ep.documents(env)
    ep.drain(env)
    assert remote.sent == []
    assert set_default(env, "cloud_allowed", version=1).status_code == 200
    assert ep.queued(env) == 1
    ep.drain(env)
    assert len(remote.sent) == 3


def test_a_region_set_during_the_job_stops_the_next_batch(env, remote):
    ep.documents(env)
    ep.drain_derive(env)
    remote.on_call = lambda n: save(env, model_regions=["eu"]) if n == 1 else None
    assert embed_job.run(env.tenant, env.pid, remote)["stopped"] == "policy"
    assert len(remote.sent) == 1
