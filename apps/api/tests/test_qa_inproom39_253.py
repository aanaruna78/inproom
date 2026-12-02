"""Independent QA: real API processes, natural leases, settings retention and outage probes."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text

from app.db import get_engine
from app.models.contract import ModelUnavailable
from app.models.registry import get_models
from app.modules import model_capacity as mc
from tests import test_model_api_integration as api
from tests import test_model_capacity_integration as cap
from tests import test_model_regions_integration as regions

env, e, fake = api.env, api.e, api.fake
pytestmark = pytest.mark.integration
SUPPORT = Path(__file__).resolve().parent / "qa_support"  # the QA API process (qa_api_server.py)
OUT = Path(tempfile.gettempdir()) / "inproom-qa-39-253"  # its logs
OUT.mkdir(exist_ok=True)


def port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_until(check, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return
        time.sleep(0.05)
    raise AssertionError("QA condition did not become true")


@pytest.mark.slow  # real 30-second waits: the daily run only
def test_two_actual_api_processes_share_capacity_and_expire_a_killed_call(e, fake, monkeypatch, tokens):
    cap.limit(monkeypatch, 2)
    task_seconds = 5
    server_env = dict(os.environ) | {
        "QA_PUBLIC_JWKS": json.dumps(tokens.jwks()),
        "QA_TASK_SECONDS": str(task_seconds),
        "PYTHONPATH": f"{SUPPORT}:{Path.cwd()}",
    }
    ports = [port(), port()]
    logs, processes = [], []
    release, entered = threading.Event(), []

    def hold(body):
        entered.append(1)
        release.wait(45)
        return api.answer(1)["text"]

    fake.script[:] = [{"text": hold}]
    headers = e.h()
    path = f"/v1/projects/{e.pid}/models/tasks/knowledge.answer@1"

    def ask_at(p):
        try:
            return httpx.post(
                f"http://127.0.0.1:{p}{path}",
                json={"question": api.QUESTION},
                headers=headers | {"Idempotency-Key": uuid.uuid4().hex},
                timeout=10,
            )
        except httpx.HTTPError:
            return None  # expected for the client whose API process was killed

    try:
        for i, p in enumerate(ports):
            log = (OUT / f"api-process-{i}.log").open("w")
            logs.append(log)
            processes.append(
                subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "uvicorn",
                        "qa_api_server:app",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(p),
                    ],
                    env=server_env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
            )
        for p in ports:

            def ready(p=p):
                try:
                    return httpx.get(f"http://127.0.0.1:{p}/healthz", timeout=1).status_code == 200
                except httpx.HTTPError:
                    return False

            wait_until(ready)
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = [pool.submit(ask_at, p) for p in ports]
            wait_until(lambda: len(entered) == 2)
            busy = ask_at(ports[1])
            assert (busy.status_code, busy.json()["code"]) == (503, "MODEL_BUSY")
            assert len(entered) == 2
            processes[0].kill()
            processes[0].wait(timeout=5)
            release.set()
            replies = [f.result(timeout=10) for f in pending]
            assert replies[1].status_code == 200
        m = get_models()[0]
        key = mc.key(m.ref, m.base_url)
        with get_engine().connect() as c:
            remaining = c.execute(text("SELECT expires_at FROM model_slots WHERE model=:m"), {"m": key}).all()
        assert len(remaining) == 1  # crashed process could not release its slot
        lease_end = remaining[0][0].timestamp()
        fake.script[:] = [api.answer(1)]
        assert ask_at(ports[1]).status_code == 200  # surviving process can use the other slot
        while time.time() <= lease_end + 0.05:
            time.sleep(min(0.2, max(0.01, lease_end + 0.05 - time.time())))
        assert ask_at(ports[1]).status_code == 200
        assert e.q("SELECT count(*) FROM model_slots WHERE model=:m", m=key) == 0
    finally:
        release.set()
        for p in processes:
            if p.poll() is None:
                p.terminate()
                p.wait(timeout=10)
        for log in logs:
            log.close()


@pytest.mark.slow  # real 30-second waits: the daily run only
def test_only_one_recovery_probe_is_in_flight_after_the_cooldown(e, fake):
    cap.fail(5)
    cap.sql("UPDATE model_health SET down_until = now() WHERE model=:m")
    # A valid provider request can last 60 seconds; the first recovery probe is still in flight after 30.
    with mc.slot(*cap.first(), 60):
        time.sleep(31)
        with pytest.raises(ModelUnavailable), mc.slot(*cap.first(), 60):
            pass


def test_retention_partial_updates_keep_unsent_fields_and_stale_saves_change_nothing(env):
    e = env
    first = {"keep_revisions": 77, "superseded_days": 700, "deleted_days": 300}
    regions.save(e, model_regions=["eu"], sources={"retention": first})
    url = f"/v1/projects/{e.pid}/settings"
    for name, value in (("keep_revisions", 81), ("superseded_days", 777), ("deleted_days", 333)):
        current = e.client.get(url, headers=e.h()).json()
        response = e.client.put(
            url,
            json={"settings": {"sources": {"retention": {name: value}}}},
            headers=e.h(**{"If-Match": f'"{current["version"]}"'}),
        )
        assert response.status_code == 200
        first[name] = value
        assert response.json()["settings"]["sources"]["retention"] == first
        assert response.json()["settings"]["model_regions"] == ["eu"]
    before = e.client.get(url, headers=e.h()).json()
    stale = e.client.put(
        url,
        json={"settings": {"sources": {"retention": {"deleted_days": 30}}}},
        headers=e.h(**{"If-Match": '"1"'}),
    )
    assert stale.status_code == 412
    assert e.client.get(url, headers=e.h()).json() == before


@pytest.mark.slow  # real 30-second waits: the daily run only
def test_a_second_http_call_cannot_join_a_slow_recovery_probe(e, fake):
    fake.script[:] = [{"status": 503}]
    for _ in range(5):
        assert api.ask(e).json()["code"] == "MODEL_OVERLOADED"
    assert api.ask(e).json()["code"] == "MODEL_UNAVAILABLE" and len(fake.requests) == 5
    cap.sql("UPDATE model_health SET down_until = now() WHERE model=:m")
    fake.requests.clear()
    release = threading.Event()

    def slow(body):
        release.wait(45)
        return api.answer(1)["text"]

    fake.script[:] = [{"text": slow}]
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(api.ask, e)
            wait_until(lambda: len(fake.requests) == 1)
            time.sleep(31)
            second = pool.submit(api.ask, e)
            time.sleep(0.8)
            sent = len(fake.requests)
            release.set()
            responses = [first.result(timeout=10), second.result(timeout=10)]
        print(
            "Concurrent recovery HTTP requests:",
            sent,
            "response statuses:",
            [r.status_code for r in responses],
        )
        assert sent == 1, "A second recovery request reached the provider while the first was still in flight"
        assert responses[1].status_code == 503 and responses[1].json()["code"] == "MODEL_UNAVAILABLE"
    finally:
        release.set()
