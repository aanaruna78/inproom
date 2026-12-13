"""INPROOM-294 (story INPROOM-44 AC 3, 4): crashes, timeouts, retries, replays and races never send a write
twice on their own. A write whose result is not known holds the instance for a project admin."""

import threading
import uuid

import pytest
from sqlalchemy import text

from app.tools import writes
from tests import test_confluence_sources_integration as conf
from tests.fakes.tool_writes import Crash, FakeWrites
from tests.tool_helpers import approved, write

pytestmark = pytest.mark.integration
env = conf.env
selected = conf.selected


@pytest.fixture
def fake():
    f = FakeWrites()
    for tool in writes.TARGETS:
        writes.install(tool, f)
    yield f
    for tool in writes.TARGETS:
        writes.install(tool, None)


def target(x):
    return {"source_id": x.sid, "page_id": "101"}


def effect(x, column="status"):
    return x.q(f"SELECT {column} FROM process_effects WHERE tenant_id=:t AND tool IS NOT NULL")


def instance(x):
    return x.client.get(x.url, headers=x.h()).json()


def test_a_crash_after_started_is_in_progress_then_held_never_sent_again(selected, fake, owner_engine):
    x = selected
    ref = approved(x, target(x))
    fake.modes = ["crash"]
    with pytest.raises(BaseException) as stopped:
        write(x, "confluence.write", ref)
    crashed = stopped.value
    if isinstance(crashed, BaseExceptionGroup):  # the test client's task group wraps it
        crashed = crashed.subgroup(Crash)
    assert crashed is not None
    assert effect(x) == "started" and len(fake.written) == 1  # it reached the provider; nobody recorded it
    busy = write(x, "confluence.write", ref)
    assert (busy.status_code, busy.json()["code"], busy.json()["retryable"]) == (
        409,
        "TOOL_WRITE_IN_PROGRESS",
        True,
    )
    with owner_engine.begin() as conn:  # the sender's timeout and margin have passed
        conn.execute(
            text("UPDATE process_effects SET sent_at = sent_at - interval '1 hour' WHERE tenant_id=:t"),
            {"t": x.tenant},
        )
    held = write(x, "confluence.write", ref)
    assert (held.status_code, held.json()["code"]) == (409, "PROCESS_EFFECT_UNKNOWN")
    assert (instance(x)["status"], effect(x)) == ("held", "unknown")
    assert len(fake.attempts) == 1  # never sent again on its own


@pytest.mark.parametrize("mode", ["timeout", "unknown"])
def test_a_timeout_after_sending_holds_the_instance(selected, fake, mode):
    x = selected
    ref = approved(x, target(x))
    fake.modes = [mode]
    r = write(x, "confluence.write", ref)
    assert (r.status_code, r.json()["code"], r.json()["retryable"]) == (409, "PROCESS_EFFECT_UNKNOWN", False)
    assert (instance(x)["hold"]["code"], effect(x)) == ("PROCESS_EFFECT_UNKNOWN", "unknown")
    for _ in range(3):  # retries change nothing while it is held
        assert write(x, "confluence.write", ref).json()["code"] == "PROCESS_NOT_ACTIVE"
    assert len(fake.attempts) == 1


def test_retries_and_replays_send_once(selected, fake):
    x = selected
    ref = approved(x, target(x))
    key = uuid.uuid4().hex
    first = write(x, "confluence.write", ref, key=key)
    replays = [write(x, "confluence.write", ref, key=key) for _ in range(3)]  # the same request again
    retries = [write(x, "confluence.write", ref) for _ in range(3)]  # new requests for the same write
    assert all(r.json() == first.json() for r in replays)
    assert {r.json()["ledger"] for r in retries} == {"reused"}
    assert {r.json()["result"]["id"] for r in [first, *retries]} == {"W-1"}
    assert len(fake.attempts) == 1 and effect(x, "sends") == 1


class Blocking(FakeWrites):
    """Holds the first send until released, so a second call arrives while it is in flight."""

    def __init__(self) -> None:
        super().__init__()
        self.inside, self.release = threading.Event(), threading.Event()

    def send(self, call, tool, target, body, key):
        self.inside.set()
        assert self.release.wait(10)
        return super().send(call, tool, target, body, key)


def test_two_calls_for_the_same_write_at_once_send_it_once(selected):
    x = selected
    ref = approved(x, target(x))
    slow = Blocking()
    writes.install("confluence.write", slow)
    try:
        out = {}
        first = threading.Thread(target=lambda: out.update(a=write(x, "confluence.write", ref)))
        first.start()
        assert slow.inside.wait(10)
        second = write(x, "confluence.write", ref)  # while the first is being sent
        slow.release.set()
        first.join(10)
    finally:
        writes.install("confluence.write", None)
    assert (second.status_code, second.json()["code"]) == (409, "TOOL_WRITE_IN_PROGRESS")
    assert out["a"].status_code == 200 and out["a"].json()["ledger"] == "sent"
    assert len(slow.attempts) == 1 and effect(x) == "succeeded"
