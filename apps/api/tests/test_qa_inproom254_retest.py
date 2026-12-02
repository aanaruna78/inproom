"""Independent INPROOM-254 retest: actual API processes, a dead probe, natural expiry, SQL security."""

import json
import os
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
from alembic import command
from sqlalchemy import create_engine, text

from app.db import get_engine
from tests import test_model_api_integration as api
from tests import test_model_capacity_integration as cap
from tests import test_rls_integration as rls
from tests.test_qa_inproom39_253 import port, wait_until

env, e, fake = api.env, api.e, api.fake
scratch_database = rls.scratch_database
pytestmark = pytest.mark.integration
SUPPORT = Path(__file__).resolve().parent / "qa_support"  # the QA API process (qa_api_server.py)
OUT = Path(tempfile.gettempdir()) / "inproom-qa-254-retest"  # its logs
OUT.mkdir(exist_ok=True)


@pytest.mark.slow  # real 30-second waits: the daily run only
def test_one_probe_across_two_api_processes_and_natural_expiry_after_killing_it(e, fake, monkeypatch, tokens):
    cap.limit(monkeypatch, 3)  # capacity would permit a second call: the recovery gate must forbid it
    fake.script[:] = [{"status": 503}]
    for _ in range(5):
        assert api.ask(e).json()["code"] == "MODEL_OVERLOADED"
    assert api.ask(e).json()["code"] == "MODEL_UNAVAILABLE"
    assert len(fake.requests) == 5
    cap.sql("UPDATE model_health SET down_until = now() WHERE model=:m")  # initial cooldown only
    fake.requests.clear()
    release = threading.Event()

    def hold(body):
        release.wait(100)
        return api.answer(1)["text"]

    fake.script[:] = [{"text": hold}]
    server_env = dict(os.environ) | {
        "QA_PUBLIC_JWKS": json.dumps(tokens.jwks()),
        "QA_TASK_SECONDS": "60",
        "PYTHONPATH": f"{SUPPORT}:{Path.cwd()}",
    }
    ports, logs, processes = [port(), port()], [], []
    headers = e.h()
    path = f"/v1/projects/{e.pid}/models"

    def ask_at(p):
        try:
            return httpx.post(
                f"http://127.0.0.1:{p}{path}/tasks/knowledge.answer@1",
                json={"question": api.QUESTION},
                headers=headers | {"Idempotency-Key": uuid.uuid4().hex},
                timeout=95,
            )
        except httpx.HTTPError:
            return None  # the HTTP client of the killed API loses its connection

    def model_list():
        response = httpx.get(f"http://127.0.0.1:{ports[1]}{path}", headers=headers, timeout=5)
        assert response.status_code == 200
        return response.json()["models"]

    try:
        for i, p in enumerate(ports):
            log = (OUT / f"recovery-api-process-{i}.log").open("w")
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
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(ask_at, ports[0])
            wait_until(lambda: len(fake.requests) == 1)
            time.sleep(31)
            assert model_list()[0]["state"] == "down"
            denied = ask_at(ports[1])
            assert (denied.status_code, denied.json()["code"]) == (503, "MODEL_UNAVAILABLE")
            assert denied.headers["Retry-After"] and len(fake.requests) == 1
            print("Two-process probe gate holds after 31 real seconds", flush=True)
            processes[0].kill()
            processes[0].wait(timeout=5)
            assert pending.result(timeout=5) is None
        release.set()
        with get_engine().connect() as conn:
            row = conn.execute(
                text(
                    "SELECT s.expires_at FROM model_health h JOIN model_slots s ON s.lease=h.probe "
                    "WHERE h.model=:m"
                ),
                {"m": cap.mc.key(*cap.first())},
            ).one()
        lease_end = row.expires_at.timestamp()
        assert time.time() < lease_end
        assert ask_at(ports[1]).json()["code"] == "MODEL_UNAVAILABLE"
        assert len(fake.requests) == 1
        print("Killed probe remains gated until natural expiry; no expiry timestamp was changed", flush=True)
        while time.time() <= lease_end + 0.05:
            time.sleep(min(0.2, max(0.01, lease_end + 0.05 - time.time())))
        fake.script[:] = [api.answer(1)]
        assert ask_at(ports[1]).status_code == 200
        assert len(fake.requests) == 2 and model_list()[0]["state"] == "ready"
        assert e.q("SELECT count(*) FROM model_health WHERE model=:m", m=cap.mc.key(*cap.first())) == 0
        print("Natural expiry admitted one replacement probe; successful result restored ready", flush=True)
    finally:
        release.set()
        for process in processes:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
        for log in logs:
            log.close()


def test_migration_roundtrip_preserves_security_definer_and_execute_grants(scratch_database):
    cfg = rls._alembic(scratch_database)
    engine = create_engine(scratch_database)

    def definitions():
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT proname, pg_get_functiondef(oid), prosecdef, proconfig, "
                    "has_function_privilege('inproom_app',oid,'EXECUTE') AS app_exec, "
                    "EXISTS (SELECT 1 FROM aclexplode(coalesce(proacl,acldefault('f',proowner))) "
                    "WHERE grantee=0 AND privilege_type='EXECUTE') AS public_exec "
                    "FROM pg_proc WHERE proname IN "
                    "('acquire_model_slot','release_model_slot','model_states') "
                    "AND pronamespace='public'::regnamespace ORDER BY proname"
                )
            ).all()
        assert len(rows) == 3
        assert all(row.prosecdef and row.app_exec and not row.public_exec for row in rows)
        assert all("search_path=public, pg_temp" in row.proconfig for row in rows)
        return rows

    try:
        command.upgrade(cfg, "head")
        before = definitions()
        command.downgrade(cfg, "0033_model_capacity")
        definitions()
        with engine.connect() as conn:
            assert not conn.execute(
                text(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_name='model_health' AND column_name='probe'"
                )
            ).first()
        command.upgrade(cfg, "head")
        assert definitions() == before
    finally:
        engine.dispose()
