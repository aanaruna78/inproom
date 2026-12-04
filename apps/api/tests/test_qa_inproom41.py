"""Independent INPROOM-41 walkthrough and parser boundary probes."""

import copy
import json
import os
import uuid
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from app.processes import engine, validate
from tests.auth_helpers import bearer
from tests.test_process_definitions_integration import BASE, env, source
from tests.test_process_definitions_unit import MINIMAL
from tests.test_process_pins_integration import put, settings

__all__ = ["env"]
pytestmark = pytest.mark.integration


@pytest.fixture
def probe(env):
    # Observe HTTP 500s instead of having TestClient re-raise server exceptions.
    client = TestClient(env.client.app, raise_server_exceptions=False)

    def request(method, path, *, headers=None, **body):
        response = client.request(method, path, headers=headers or env.h(), json=body or None)
        directory = os.environ.get("INPROOM_QA41_EVIDENCE_DIR", "build/qa-inproom41")
        evidence = Path(__file__).resolve().parents[3] / directory / "api-responses.jsonl"
        evidence.parent.mkdir(parents=True, exist_ok=True)
        with evidence.open("a") as stream:
            stream.write(
                json.dumps(
                    {
                        "method": method,
                        "path": path,
                        "status": response.status_code,
                        "response": response.text[:20000],
                        "stored_versions": env.q(
                            "SELECT count(*) FROM process_definitions WHERE tenant_id=:t"
                        ),
                    }
                )
                + "\n"
            )
        return response

    return request


def publish(probe, src, fmt="yaml", headers=None):
    return probe(
        "POST", BASE, source=src, format=fmt, headers=(headers or {}) | {"Idempotency-Key": uuid.uuid4().hex}
    )


def test_walkthrough_builtins_and_tenant_publish_pin_migrate(env, probe):
    listed = probe("GET", BASE)
    assert listed.status_code == 200
    assert {p["key"] for p in listed.json()} == {"sdlc", "stlc"}
    assert settings(env)["settings"]["processes"] == {"sdlc": 1, "stlc": 1}
    pins = probe("GET", f"/v1/projects/{env.pid}/processes").json()
    assert [(p["key"], p["version"]) for p in pins if p["main"]] == [("sdlc", 1)]
    for key in ("sdlc", "stlc"):
        item = probe("GET", f"{BASE}/{key}/versions/1").json()
        d = validate.definition(item["source"])
        state = engine.start(d)
        for _ in range(100):
            if state.status == "completed":
                break
            stage = d.stage(state.stage)
            outcome = "approved" if stage.kind == "approval" else "done"
            state = engine.advance(
                d,
                state,
                engine.Event(
                    outcome,
                    roles=frozenset({"project_admin"}),
                    evidence=frozenset(stage.evidence),
                    approvals=stage.approval.approvers if stage.approval else 0,
                    system=stage.kind == "agent",
                ),
            )
        assert state.status == "completed" and state.stage in d.end

    assert publish(probe, source(), headers=env.h()).status_code == 201
    as_json = json.dumps(yaml.safe_load(source()), sort_keys=True)
    assert publish(probe, as_json, "json", env.h()).status_code == 200
    assert publish(probe, source(name="Conflict"), headers=env.h()).status_code == 409
    assert publish(probe, source(version=3), headers=env.h()).status_code == 409
    assert publish(probe, source(key="sdlc"), headers=env.h()).json()["code"] == "PROCESS_KEY_RESERVED"
    assert (
        put(
            env, processes={"sdlc": 1, "stlc": 1, "acme-delivery": 1}, process_package="acme-delivery@1"
        ).status_code
        == 200
    )

    newer = yaml.safe_load(source(version=2))
    newer["stages"][0]["id"] = "draft"
    newer["start"] = "draft"
    for transition in newer["transitions"]:
        for field in ("from", "to"):
            if transition[field] == "work":
                transition[field] = "draft"
    newer["migrates_from"] = {"from_version": 1, "stages": {"work": "draft"}}
    assert publish(probe, yaml.safe_dump(newer), headers=env.h()).status_code == 201
    old = validate.definition(source())
    new = validate.definition(yaml.safe_dump(newer))
    assert engine.migrate(engine.start(old), old, new).stage == "draft"
    assert put(env, processes={"sdlc": 1, "stlc": 1, "acme-delivery": 2}).status_code == 200
    assert settings(env)["settings"]["process_package"] == "acme-delivery@2"
    newer.update(version=3)
    newer.pop("migrates_from")
    assert publish(probe, yaml.safe_dump(newer), headers=env.h()).status_code == 201
    for version in (1, 3):
        refused = put(env, processes={"sdlc": 1, "stlc": 1, "acme-delivery": version})
        assert (refused.status_code, refused.json()["code"]) == (422, "PROCESS_MIGRATION_MISSING")
    assert put(env, write_mode="draft_only").status_code == 200
    assert settings(env)["settings"]["processes"]["acme-delivery"] == 2
    assert put(env, processes={"sdlc": 1, "stlc": 1}).status_code == 422
    assert env.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='process.published'") == 3


def test_walkthrough_validation_reports_multiple_paths_and_never_stores(env, probe):
    data = copy.deepcopy(MINIMAL)
    data["stages"][0].update(roles=["wizard"], evidence=["vibes"], tools=["shell.exec"])
    data["stages"][1]["approval"]["scope"] = "budget"
    src = yaml.safe_dump(data)
    response = probe("POST", BASE + "/validate", source=src)
    assert response.status_code == 200 and response.json()["valid"] is False
    paths = {p["path"] for p in response.json()["problems"]}
    assert paths == {
        "stages[0].roles[0]",
        "stages[0].evidence[0]",
        "stages[0].tools[0]",
        "stages[1].approval.scope",
    }
    response = publish(probe, src, headers=env.h())
    assert response.status_code == 422 and response.json()["code"] == "PROCESS_DEFINITION_INVALID"
    assert env.q("SELECT count(*) FROM process_definitions WHERE tenant_id=:t") == 0


def test_walkthrough_other_tenant_cannot_create_with_a_foreign_process(env, probe, tokens):
    assert publish(probe, source(), headers=env.h()).status_code == 201
    other = bearer(tokens.mint(tenant_id=uuid.uuid4(), user_id="bob", roles=["tenant_admin"]))
    assert {p["key"] for p in probe("GET", BASE, headers=other).json()} == {"sdlc", "stlc"}
    assert probe("GET", BASE + "/acme-delivery/versions/1", headers=other).status_code == 404
    ws = probe("POST", "/v1/workspaces", slug="bob", name="Bob", headers=other).json()
    denied = probe(
        "POST",
        f"/v1/workspaces/{ws['id']}/projects",
        headers=other,
        key="BOB",
        name="Bob",
        process_package="acme-delivery@1",
    )
    assert (denied.status_code, denied.json()["code"]) == (422, "PROCESS_NOT_FOUND")


@pytest.mark.parametrize("fmt,depth", [("yaml", 600), ("json", 1200)])
@pytest.mark.parametrize("endpoint", ["validate", "publish"])
def test_deep_sources_are_refused_without_a_server_error(env, probe, fmt, depth, endpoint):
    src = "[" * depth + "0" + "]" * depth
    if endpoint == "publish":
        response = publish(probe, src, fmt, env.h())
        assert response.status_code == 422, response.text
    else:
        response = probe("POST", BASE + "/validate", source=src, format=fmt)
        assert response.status_code == 200, response.text
        assert response.json()["valid"] is False
        assert response.json()["problems"]
    assert env.q("SELECT count(*) FROM process_definitions WHERE tenant_id=:t") == 0


@pytest.mark.parametrize("endpoint", ["validate", "publish"])
def test_explicit_yaml_tags_are_refused_as_documented(env, probe, endpoint):
    src = source().replace("name: Tiny", "name: !!str Tiny")
    assert "!!str" in src
    if endpoint == "publish":
        response = publish(probe, src, headers=env.h())
        assert response.status_code == 422, response.text
    else:
        response = probe("POST", BASE + "/validate", source=src)
        assert response.status_code == 200 and response.json()["valid"] is False, response.text
    assert env.q("SELECT count(*) FROM process_definitions WHERE tenant_id=:t") == 0
