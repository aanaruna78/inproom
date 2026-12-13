"""Optional malware scanning of uploads (INPROOM-305 / story INPROOM-46, agreed 2026-12-13).

With `INPROOM_CLAMAV_ADDRESS` (`host:port`) set, every project upload is streamed to clamd (`zINSTREAM`)
before anything is stored:
- `stream: OK` -> "clean";
- `stream: <signature> FOUND` -> `Infected`, and the upload is refused (422 `DOCUMENT_INFECTED`);
- clamd's own size limit -> `TooLarge` (413 `SCAN_LIMIT_EXCEEDED`, not retryable);
- no answer, a timeout or any other reply -> `Unavailable` (503 `SCANNER_UNAVAILABLE`, retryable).
Without a scanner, the result is "not_scanned", kept with the revision so nobody mistakes it for clean.
"""

import socket
import struct

from app.config import get_settings

CHUNK = 64 * 1024
CLEAN, NOT_SCANNED = "clean", "not_scanned"


class ScanError(Exception):
    pass


class Infected(ScanError):
    def __init__(self, signature: str):
        super().__init__(signature)
        self.signature = signature


class TooLarge(ScanError):
    pass


class Unavailable(ScanError):
    pass


def _address(value: str) -> tuple[str, int]:
    host, _, port = value.strip().rpartition(":")
    if not host or not port.isdigit():
        raise Unavailable(f"INPROOM_CLAMAV_ADDRESS must be host:port, not {value!r}")
    return host.strip("[]"), int(port)


def configured() -> bool:
    return bool(get_settings().clamav_address)


def scan(data: bytes) -> str:
    """CLEAN or NOT_SCANNED; raises Infected, TooLarge or Unavailable."""
    settings = get_settings()
    if not settings.clamav_address:
        return NOT_SCANNED
    host, port = _address(settings.clamav_address)
    try:
        with socket.create_connection((host, port), timeout=settings.clamav_timeout_seconds) as s:
            s.settimeout(settings.clamav_timeout_seconds)
            s.sendall(b"zINSTREAM\0")
            for i in range(0, len(data), CHUNK):
                chunk = data[i : i + CHUNK]
                s.sendall(struct.pack(">I", len(chunk)) + chunk)
            s.sendall(struct.pack(">I", 0))
            reply = b""
            while not reply.endswith(b"\0") and len(reply) < 4096:
                got = s.recv(4096)
                if not got:
                    break
                reply += got
    except OSError as exc:  # refused, reset, timed out
        raise Unavailable(f"the malware scanner did not answer ({type(exc).__name__})") from exc
    answer = reply.rstrip(b"\0").decode("utf-8", "replace").strip()
    if answer.endswith(": OK"):
        return CLEAN
    if answer.endswith(" FOUND"):
        return _infected(answer)
    if "size limit exceeded" in answer.lower():
        raise TooLarge("the file is larger than the malware scanner accepts")
    raise Unavailable(f"the malware scanner answered {answer[:120]!r}")


def _infected(answer: str) -> str:
    signature = answer.split(":", 1)[-1].removesuffix(" FOUND").strip()[:200] or "unknown"
    raise Infected(signature)
