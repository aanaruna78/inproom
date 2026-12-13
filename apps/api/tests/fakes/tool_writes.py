"""A fake write provider behind the write adapter contract (INPROOM-293). It honours idempotency keys like a
provider that supports them: the same key returns the first result and writes nothing new."""

from typing import Any

import httpx

from app.tools import writes


class Crash(BaseException):
    """The process stops mid-send: nothing after the send runs (not an Exception, so nothing catches it)."""


class FakeWrites:
    timeout_s = 30

    def __init__(self) -> None:
        # The next sends' modes: "ok" (default), "refuse", "not_sent", "unknown", "timeout", "crash".
        self.modes: list[str] = []
        self.attempts: list[dict[str, Any]] = []  # every send the broker made
        self.written: dict[str, dict[str, Any]] = {}  # idempotency key -> what the provider holds

    def send(self, call: Any, tool: str, target: dict[str, Any], body: Any, key: str) -> dict[str, Any]:
        mode = self.modes.pop(0) if self.modes else "ok"
        self.attempts.append({"tool": tool, "target": target, "body": body, "key": key, "mode": mode})
        if mode == "refuse":
            raise writes.Refused("PROVIDER_REFUSED", "the provider refused the change")
        if mode == "not_sent":
            raise writes.NotSent("connection refused")
        if key not in self.written:
            self.written[key] = {"id": f"W-{len(self.written) + 1}", "tool": tool}
        if mode == "crash":
            raise Crash
        if mode == "unknown":
            raise TimeoutError("read timed out after sending")
        if mode == "timeout":
            raise httpx.ReadTimeout("read timed out")
        return self.written[key]
