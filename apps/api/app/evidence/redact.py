"""Scrub at write (INPROOM-299 / story INPROOM-45, agreed 2026-12-13).

Every target, receipt, error and reason passes through `scrub` before it is stored in the evidence ledger, the
effect ledger or the audit log:
- a value under a secret-like key (token, secret, password, authorization, cookie, api key, private key,
  credential, session…) is replaced whatever it is;
- a credential pattern inside any string (bearer tokens, JWTs, private keys, cloud and SaaS key formats,
  passwords in URLs) is replaced where it occurs, so the rest of the text stays readable.

Each replacement is `[redacted:<first 12 hex of the secret's SHA-256>]`: equal secrets can be correlated, but
none is stored. Scrubbing is idempotent: an existing marker is kept, so a value scrubbed by the broker and
again by the ledger keeps its original secret's marker (INPROOM-304). The result is also storable in
PostgreSQL: NUL characters become U+FFFD and non-finite numbers become strings. Approved proposal bodies are
never passed through here: they are stored as approved.
"""

import hashlib
import math
import re
from typing import Any

SECRET_KEY = re.compile(
    r"(^|[-_.\s])(token|secret|password|passwd|pwd|authorization|auth|cookie|api[-_]?key|apikey|private[-_]?key"
    r"|client[-_]?secret|credentials?|session(?:[-_]?id)?|signature|x-api-key)($|[-_.\s])",
    re.IGNORECASE,
)
_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9\-._~+/]{8,}=*"),
    re.compile(r"(?i)\bbasic\s+[A-Za-z0-9+/]{12,}={0,2}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),  # a JWT
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),  # AWS access key ids
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b|\bgithub_pat_[A-Za-z0-9_]{30,}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"),  # Slack
    re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b"),  # OpenAI and Anthropic style keys
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),  # Google API keys
    re.compile(r"\bATATT[0-9A-Za-z_=-]{20,}\b"),  # Atlassian API tokens
]
_URL_PASSWORD = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^\s/:@]+:)([^\s/@]+)(@)")


MARKER = re.compile(r"\[redacted:[0-9a-f]{12}\]")


def is_marker(value: Any) -> bool:
    """An existing marker is kept as it is, so scrubbing twice changes nothing (INPROOM-304)."""
    return isinstance(value, str) and MARKER.fullmatch(value) is not None


def marker(secret: str) -> str:
    return f"[redacted:{hashlib.sha256(secret.encode('utf-8', 'surrogatepass')).hexdigest()[:12]}]"


def secret_key(key: str) -> bool:
    return bool(SECRET_KEY.search(str(key)))


def scrub_text(text: str) -> str:
    text = text.replace("\x00", "�")
    text = _URL_PASSWORD.sub(
        lambda m: m.group(0) if is_marker(m.group(2)) else m.group(1) + marker(m.group(2)) + m.group(3), text
    )
    for p in _PATTERNS:
        text = p.sub(lambda m: marker(m.group(0)), text)
    return text


def _whole(value: Any) -> str:
    import json

    raw = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
    return marker(raw)


def scrub(value: Any) -> Any:
    """`value` with every secret replaced, and storable as JSONB."""
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, bool) or value is None or isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key = scrub_text(str(k))
            hide = secret_key(str(k)) and v not in (None, "", [], {}) and not is_marker(v)
            out[key] = _whole(v) if hide else scrub(v)
        return out
    if isinstance(value, list | tuple):
        return [scrub(v) for v in value]
    return scrub_text(str(value))
