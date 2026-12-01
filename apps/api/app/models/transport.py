"""One bounded JSON POST to a model provider (INPROOM-235).

Never retries (the gateway owns attempts), never follows redirects, ignores the environment's proxy settings,
caps the response size, and ends within `timeout` in all: an HTTP timeout only bounds each read, so a server
that drips bytes could otherwise hold the call open forever. Errors never carry the provider's text, which may
quote the prompt or the credential.
"""

import json
import logging
import queue
import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx

from app.models.contract import ModelError, ModelRequestRejected, ModelTimeout, ModelUnavailable

# At DEBUG these libraries log response headers, in which a provider may repeat the credential (INPROOM-242).
for _name in ("httpcore", "httpx"):
    logging.getLogger(_name).setLevel(logging.WARNING)

MAX_RESPONSE_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class Reply:
    status: int
    headers: httpx.Headers
    body: Any  # parsed JSON; None when it is not JSON


class Transport:
    def __init__(self, base_url: str, headers: dict[str, str], transport: httpx.BaseTransport | None = None):
        self._base, self._transport = base_url, transport
        self._headers = {"User-Agent": "inproom-models", "Accept": "application/json"} | headers
        self._headers["Accept-Encoding"] = "identity"  # a small compressed reply cannot become a huge one

    def post(self, path: str, body: dict[str, Any], timeout: float) -> Reply:
        return self._send("POST", path, body, timeout)

    def get(self, path: str, timeout: float) -> Reply:
        return self._send("GET", path, None, timeout)

    def _send(self, method: str, path: str, body: dict[str, Any] | None, timeout: float) -> Reply:
        done: queue.SimpleQueue = queue.SimpleQueue()
        deadline = time.monotonic() + timeout
        client = httpx.Client(
            base_url=self._base,
            headers=self._headers,
            timeout=httpx.Timeout(timeout, connect=min(timeout, 10.0)),
            follow_redirects=False,
            trust_env=False,
            transport=self._transport,
        )

        def work() -> None:
            try:
                done.put(self._exchange(client, method, path, body, deadline))
            except ModelError as exc:
                done.put(exc)
            except httpx.TimeoutException:
                done.put(ModelTimeout("The model did not answer in time"))
            except httpx.HTTPError as exc:
                done.put(ModelUnavailable(f"The model could not be reached ({type(exc).__name__})"))
            except Exception as exc:  # noqa: BLE001 - never let a message that may hold the request escape
                done.put(ModelUnavailable(f"The model call failed ({type(exc).__name__})"))
            finally:
                client.close()

        threading.Thread(target=work, daemon=True, name="model-call").start()
        try:
            result = done.get(timeout=timeout)
        except queue.Empty:
            client.close()  # ends the worker at its next read, even one still waiting for headers
            raise ModelTimeout("The model did not answer in time") from None
        if isinstance(result, ModelError):
            raise result
        return result

    @staticmethod
    def _exchange(
        client: httpx.Client, method: str, path: str, body: dict[str, Any] | None, deadline: float
    ) -> Reply:
        with client.stream(method, path, json=body) as response:
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise ModelUnavailable("The model sent an encoding that was not accepted")
            data = bytearray()
            for chunk in response.iter_bytes():
                data += chunk
                if len(data) > MAX_RESPONSE_BYTES:
                    raise ModelRequestRejected("The model's response is too large")
                if time.monotonic() > deadline:
                    raise ModelTimeout("The model did not answer in time")
            status, headers = response.status_code, response.headers
        if 300 <= status < 400:
            raise ModelRequestRejected("The model endpoint redirected; redirects are not followed")
        try:
            parsed = json.loads(data)
        except (ValueError, RecursionError):
            parsed = None
        return Reply(status, headers, parsed)
