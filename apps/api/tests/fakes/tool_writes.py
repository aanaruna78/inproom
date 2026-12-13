"""A fake write provider behind the write adapter contract (INPROOM-293). It honours idempotency keys like a
provider that supports them: the same key returns the first result and writes nothing new."""

from typing import Any

from app.tools import writes


class FakeWrites:
    timeout_s = 30

    def __init__(self) -> None:
        self.modes: list[str] = []  # next sends: "ok" (default), "refuse", "not_sent", "unknown", "crash"
        self.attempts: list[dict[str, Any]] = []  # every send the broker made
        self.written: dict[str, dict[str, Any]] = {}  # idempotency key -> what the provider holds

    def send(self, call: Any, tool: str, target: dict[str, Any], body: Any, key: str) -> dict[str, Any]:
        mode = self.modes.pop(0) if self.modes else "ok"
        self.attempts.append({"tool": tool, "target": target, "body": body, "key": key, "mode": mode})
        if mode == "refuse":
            raise writes.Refused("PROVIDER_REFUSED", "the provider refused the change")
        if mode == "not_sent":
            raise writes.NotSent("connection refused")
        if mode == "crash":
            raise KeyboardInterrupt  # the process stops mid-send: nothing after this runs
        if key not in self.written:
            self.written[key] = {"id": f"W-{len(self.written) + 1}", "tool": tool}
        if mode == "unknown":
            raise TimeoutError("read timed out after sending")
        return self.written[key]
