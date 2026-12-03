"""INPROOM-275 (story INPROOM-41 AC 4): a project follows pinned process versions and moves them forward only
along declared stage mappings."""

import pytest
import yaml

from tests import test_confluence_sources_integration as conf
from tests.test_documents_integration import member
from tests.test_process_definitions_integration import publish, source, v2

pytestmark = pytest.mark.integration
env = conf.env


def settings(e):
    return e.client.get(f"/v1/projects/{e.pid}/settings", headers=e.h()).json()


def put(e, **values):
    current = settings(e)
    h = e.h(**{"If-Match": f'"{current["version"]}"'})
    return e.client.put(f"/v1/projects/{e.pid}/settings", json={"settings": values}, headers=h)


def pinned(e, headers=None):
    r = e.client.get(f"/v1/projects/{e.pid}/processes", headers=headers or e.h())
    assert r.status_code == 200, r.text
    return {(p["key"], p["version"], p["main"], p["builtin"]) for p in r.json()}


def v3(mapping=None):
    d = yaml.safe_load(v2())
    d.update(version=3, name="Delivery v3", migrates_from={"from_version": 2, "stages": mapping or {}})
    return yaml.safe_dump(d)


def test_a_project_follows_the_builtins_by_default(env):
    s = settings(env)["settings"]
    assert (s["processes"], s["process_package"]) == ({"sdlc": 1, "stlc": 1}, "sdlc@1")
    assert pinned(env, member(env, "v", "viewer")) == {("sdlc", 1, True, True), ("stlc", 1, False, True)}


def test_a_project_can_be_created_with_a_tenant_process(env):
    assert publish(env, source()).status_code == 201
    ws = env.client.get("/v1/workspaces", headers=env.h()).json()["items"][0]
    url = f"/v1/workspaces/{ws['id']}/projects"
    r = env.client.post(
        url, json={"key": "ACME", "name": "Acme", "process_package": "acme-delivery@1"}, headers=env.h()
    )
    assert r.status_code == 201, r.text
    s = r.json()["settings"]
    assert (s["process_package"], s["processes"]) == (
        "acme-delivery@1",
        {"sdlc": 1, "stlc": 1, "acme-delivery": 1},
    )
    missing = env.client.post(
        url, json={"key": "NOPE", "name": "Nope", "process_package": "acme-delivery@9"}, headers=env.h()
    )
    assert (missing.status_code, missing.json()["code"]) == (422, "PROCESS_NOT_FOUND")


def test_a_pin_moves_forward_along_declared_mappings_and_is_audited(env):
    publish(env, source())
    assert (
        put(
            env, processes={"sdlc": 1, "stlc": 1, "acme-delivery": 1}, process_package="acme-delivery@1"
        ).status_code
        == 200
    )
    publish(env, v2())
    publish(env, v3())
    r = put(env, processes={"sdlc": 1, "stlc": 1, "acme-delivery": 3})  # two steps, each mapped
    assert r.status_code == 200, r.text
    assert (r.json()["settings"]["process_package"], r.json()["changed_paths"]) == (
        "acme-delivery@3",  # the main process carries its pinned version
        ["process_package", "processes.acme-delivery"],
    )
    assert ("acme-delivery", 3, True, False) in pinned(env)
    audit = (
        "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='project.settings.update' "
        "AND outcome='SUCCESS'"
    )
    assert env.q(audit) == 2


def test_a_pin_without_a_mapping_backwards_or_unknown_is_refused(env):
    publish(env, source())
    put(env, processes={"sdlc": 1, "stlc": 1, "acme-delivery": 1})
    no_mapping = yaml.safe_load(v2())
    no_mapping.pop("migrates_from")
    assert publish(env, yaml.safe_dump(no_mapping)).status_code == 201
    r = put(env, processes={"sdlc": 1, "stlc": 1, "acme-delivery": 2})
    assert (r.status_code, r.json()["code"]) == (422, "PROCESS_MIGRATION_MISSING")
    assert r.json()["errors"] == [
        {
            "path": "processes.acme-delivery",
            "message": "acme-delivery@2: no stage mapping from acme-delivery@1",
        }
    ]
    assert (
        put(env, processes={"sdlc": 1, "stlc": 1}).status_code == 200
    )  # dropping a pin that is not the main one
    put(env, processes={"sdlc": 1, "stlc": 1, "acme-delivery": 2})  # newly added: any version
    back = put(env, processes={"sdlc": 1, "stlc": 1, "acme-delivery": 1})
    assert (back.status_code, back.json()["code"]) == (422, "PROCESS_MIGRATION_MISSING")
    unknown = put(env, processes={"sdlc": 1, "stlc": 1, "nope": 1})
    assert (unknown.status_code, unknown.json()["code"]) == (422, "SETTINGS_INVALID")
    assert unknown.json()["errors"][0]["loc"] == ["body", "settings", "processes", "nope"]
    main_gone = put(env, processes={"stlc": 1})
    assert (main_gone.status_code, main_gone.json()["code"]) == (422, "SETTINGS_INVALID")
    assert settings(env)["settings"]["processes"]["acme-delivery"] == 2


def test_a_client_that_does_not_send_the_pins_keeps_them(env):
    publish(env, source())
    put(env, processes={"sdlc": 1, "stlc": 1, "acme-delivery": 1}, process_package="acme-delivery@1")
    assert put(env, write_mode="draft_only").status_code == 200
    s = settings(env)["settings"]
    assert (s["process_package"], s["processes"]["acme-delivery"]) == ("acme-delivery@1", 1)


def test_the_main_process_cannot_be_unpinned_by_a_client_that_does_not_send_it(env):
    publish(env, source())
    put(env, processes={"sdlc": 1, "stlc": 1, "acme-delivery": 1}, process_package="acme-delivery@1")
    r = put(env, processes={"sdlc": 1, "stlc": 1})  # process_package not sent: it stays acme-delivery@1
    assert (r.status_code, r.json()["code"]) == (422, "SETTINGS_INVALID")
    assert r.json()["errors"][0]["loc"] == ["body", "settings", "process_package"]
