"""INPROOM-274 (story INPROOM-41 AC 2, 3, 6): tenant process versions by API."""

import json
import threading
import uuid

import pytest
import yaml
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from app.db import tenant_session
from tests import test_confluence_sources_integration as conf
from tests.test_documents_integration import member
from tests.test_process_definitions_unit import MINIMAL

pytestmark = pytest.mark.integration
env = conf.env
BASE = "/v1/process-definitions"


def source(**changes) -> str:
    return yaml.safe_dump(json.loads(json.dumps(MINIMAL)) | {"key": "acme-delivery"} | changes)


def publish(e, src, fmt="yaml", key=None, headers=None):
    h = (headers or e.h()) | {"Idempotency-Key": key or uuid.uuid4().hex}
    return e.client.post(BASE, json={"source": src, "format": fmt}, headers=h)


def v2(mapping=None, **changes):
    d = yaml.safe_load(source(version=2, name="Delivery v2"))
    d["migrates_from"] = {"from_version": 1, "stages": mapping or {}}
    d.update(changes)
    return yaml.safe_dump(d)


def stored(e):
    return e.q("SELECT count(*) FROM process_definitions WHERE tenant_id=:t")


def test_validate_names_every_problem_and_stores_nothing(env):
    ok = env.client.post(f"{BASE}/validate", json={"source": source()}, headers=env.h()).json()
    assert ok == {"valid": True, "ref": "acme-delivery@1", "problems": []}
    bad = yaml.safe_load(source())
    bad["stages"][0]["roles"] = ["wizard"]
    bad["transitions"][0]["to"] = "nowhere"
    r = env.client.post(
        f"{BASE}/validate", json={"source": yaml.safe_dump(bad)}, headers=member(env, "v", "viewer")
    )
    body = r.json()
    assert r.status_code == 200 and body["valid"] is False
    assert {p["path"] for p in body["problems"]} == {"stages[0].roles[0]", "transitions[0].to"}
    assert stored(env) == 0


def test_publish_the_next_version_replays_and_conflicts(env):
    first = publish(env, source(), key="k1")
    assert first.status_code == 201, first.text
    assert first.json() | {"published_at": None} == first.json() | {
        "key": "acme-delivery",
        "version": 1,
        "builtin": False,
        "published_at": None,
        "published_by": "alice",
    }
    assert publish(env, source(), key="k1").json() == first.json()  # the same Idempotency-Key
    as_json = publish(env, json.dumps(yaml.safe_load(source())), fmt="json")  # same content, as JSON
    assert (as_json.status_code, as_json.json()["sha256"]) == (200, first.json()["sha256"])
    other = publish(env, source(name="Something else"))
    assert (other.status_code, other.json()["code"]) == (409, "PROCESS_VERSION_CONFLICT")
    skipped = publish(env, source(version=3))
    assert (skipped.status_code, skipped.json()["code"]) == (409, "PROCESS_VERSION_CONFLICT")
    assert "next version of acme-delivery is 2" in skipped.json()["detail"]
    assert stored(env) == 1
    assert (
        env.q(
            "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='process.published' "
            "AND outcome='SUCCESS'"
        )
        == 1
    )


def test_a_new_version_needs_a_valid_stage_mapping_when_it_declares_one(env):
    assert publish(env, source()).status_code == 201
    wrong = publish(env, v2({"work": "nowhere"}))
    assert (wrong.status_code, wrong.json()["code"]) == (422, "PROCESS_DEFINITION_INVALID")
    assert any(e["path"] == "migrates_from.stages.work" for e in wrong.json()["errors"])
    missing_old = publish(env, v2({}, migrates_from={"from_version": 7, "stages": {}}))
    assert missing_old.status_code == 422
    good = publish(env, v2())
    assert (good.status_code, good.json()["version"]) == (201, 2), good.text


@pytest.mark.parametrize(
    ("src", "code", "status"),
    [
        (source(key="sdlc"), "PROCESS_KEY_RESERVED", 409),
        ("schema: [broken", "PROCESS_DEFINITION_INVALID", 422),
        (source(start="nowhere"), "PROCESS_DEFINITION_INVALID", 422),
    ],
)
def test_refused_publications_store_nothing(env, src, code, status):
    r = publish(env, src)
    assert (r.status_code, r.json()["code"]) == (status, code)
    if code == "PROCESS_DEFINITION_INVALID":
        assert r.json()["errors"] and all({"path", "message"} == set(e) for e in r.json()["errors"])
    assert stored(env) == 0


def test_publishing_needs_an_idempotency_key(env):
    r = env.client.post(BASE, json={"source": source()}, headers=env.h())
    assert (r.status_code, r.json()["code"]) == (400, "IDEMPOTENCY_KEY_REQUIRED")


@pytest.mark.parametrize("role", ["project_admin", "developer", "viewer"])
def test_only_tenant_admins_publish(env, role):
    r = publish(env, source(), headers=member(env, "mo", role))
    assert r.status_code == 403
    assert stored(env) == 0
    denied = (
        "SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='tenant.process.manage' "
        "AND outcome='DENIED'"
    )
    assert env.q(denied) == 1


def test_list_and_read_builtins_and_tenant_versions(env):
    publish(env, source())
    publish(env, v2())
    listed = {p["key"]: p for p in env.client.get(BASE, headers=member(env, "v", "viewer")).json()}
    assert listed["sdlc"] | {"name": None} == {
        "key": "sdlc",
        "name": None,
        "builtin": True,
        "latest": 1,
        "versions": [1],
    }
    assert listed["acme-delivery"]["versions"] == [1, 2] and listed["acme-delivery"]["name"] == "Delivery v2"
    one = env.client.get(f"{BASE}/acme-delivery/versions/2", headers=env.h()).json()
    assert one["definition"]["migrates_from"]["from_version"] == 1 and "Delivery v2" in one["source"]
    built = env.client.get(f"{BASE}/stlc/versions/1", headers=env.h()).json()
    assert built["builtin"] and built["source"].startswith("#") and built["published_by"] is None
    assert env.client.get(f"{BASE}/nope/versions/1", headers=env.h()).json()["code"] == "PROCESS_NOT_FOUND"
    schema = env.client.get(f"{BASE}/schema", headers=env.h()).json()
    assert schema["$id"].endswith("/process-definition/v1")


def test_a_published_version_cannot_be_changed_even_in_the_database(env):
    publish(env, source())
    for statement in (
        "UPDATE process_definitions SET name='x'",
        "DELETE FROM process_definitions",
    ):
        with pytest.raises(ProgrammingError, match="permission denied"), tenant_session(env.tenant) as conn:
            conn.execute(text(statement))
    assert stored(env) == 1


def test_two_publications_of_one_version_at_once_store_one(env):
    results = []

    def go(name):
        results.append(publish(env, source(name=name)))

    threads = [threading.Thread(target=go, args=(n,)) for n in ("One", "Two")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(r.status_code for r in results) == [201, 409]
    assert stored(env) == 1


@pytest.mark.parametrize(
    ("src", "fmt", "says"),
    [
        ("[" * 600 + "0" + "]" * 600, "yaml", "nested deeper"),  # INPROOM-277: was a 500
        ("[" * 1200 + "0" + "]" * 1200, "json", "nested deeper"),
        (source().replace("name: Tiny", "name: !!str Tiny"), "yaml", "YAML tags are not supported"),  # 278
    ],
)
def test_deep_or_tagged_sources_get_a_controlled_answer_on_both_routes(env, src, fmt, says):
    checked = env.client.post(f"{BASE}/validate", json={"source": src, "format": fmt}, headers=env.h())
    assert checked.status_code == 200 and checked.json()["valid"] is False
    assert says in checked.json()["problems"][0]["message"]
    r = publish(env, src, fmt=fmt)
    assert (r.status_code, r.json()["code"]) == (422, "PROCESS_DEFINITION_INVALID")
    assert stored(env) == 0
