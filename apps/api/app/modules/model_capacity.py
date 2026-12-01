"""Capacity and outages of models, shared by all API processes (INPROOM-251, story INPROOM-39).

Each call holds a slot (migrations 0033 and 0034) for as long as it lasts. A full or down model raises an
error that falls back to the next model the project may use. If the slots cannot be reached the call fails: it
never runs without its limit.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import text

from app.db import get_engine
from app.db_schema import APP_ROLE
from app.models.contract import (
    ModelBusy,
    ModelError,
    ModelOverloaded,
    ModelRef,
    ModelTimeout,
    ModelUnavailable,
)

log = logging.getLogger(__name__)
LEASE_MARGIN_S = 30  # past the call's own deadline
FAIR_TIMEOUT_S = 5.0  # a call given less time than this says nothing about the model when it times out
RETRY_AFTER_S = 10


def _call(sql: str, **params: object):
    with get_engine().begin() as conn:
        conn.execute(text(f"SET LOCAL ROLE {APP_ROLE}"))
        return conn.execute(text(sql), params).all()


def key(ref: ModelRef, base_url: str) -> str:
    """A model moved to another address starts with a clean record."""
    return f"{ref.name}|{base_url}|{ref.model}"


@contextmanager
def slot(ref: ModelRef, base_url: str, timeout: float) -> Iterator[None]:
    model = key(ref, base_url)
    ttl = int(timeout) + LEASE_MARGIN_S
    args = "CAST(:m AS text), CAST(:n AS integer), CAST(:t AS integer)"
    sql = f"SELECT outcome, lease FROM acquire_model_slot({args})"
    [(outcome, lease)] = _call(sql, m=model, n=ref.max_concurrent, t=ttl)
    if outcome == "busy":
        raise ModelBusy("The model is at its capacity limit", RETRY_AFTER_S)
    if outcome == "down":
        raise ModelUnavailable("The model is being skipped after repeated failures", RETRY_AFTER_S)
    result = "neutral"
    try:
        yield
        result = "ok"
    except (ModelUnavailable, ModelOverloaded):
        result = "failed"
        raise
    except ModelTimeout:
        result = "failed" if timeout >= FAIR_TIMEOUT_S else "neutral"
        raise
    except ModelError:  # it answered, or the problem is the caller's: says nothing about an outage
        raise
    finally:
        try:
            args = "CAST(:l AS uuid), CAST(:m AS text), CAST(:r AS text)"
            _call(f"SELECT release_model_slot({args})", l=lease, m=model, r=result)
        except Exception:  # noqa: BLE001 - the lease ends by itself; an answer that was paid for is not lost
            log.warning("could not release the slot of model %s", ref.name)


def states() -> dict[str, tuple[int, bool]]:
    """key -> (calls in flight, down)"""
    return {m: (n, down) for m, n, down in _call("SELECT model, in_use, down FROM model_states()")}
