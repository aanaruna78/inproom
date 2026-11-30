"""Secret values and the environment keyring (INPROOM-108; split from the vault by INPROOM-239).

AES-256-GCM with a fresh 96-bit nonce. The current key (INPROOM_SECRETS_KEY) encrypts; old keys
(INPROOM_SECRETS_OLD_KEYS) only decrypt.
"""

import base64
import hashlib
import hmac
import logging
import os
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import get_settings

log = logging.getLogger(__name__)

# Deterministic development key, used ONLY when INPROOM_ENV=local and no key is configured.
_LOCAL_DEV_KEY = hashlib.sha256(b"inproom-local-dev-only-secrets-key").digest()


class VaultError(Exception):
    """The secret could not be decrypted (wrong key, tampered data or moved ciphertext)."""


@dataclass(frozen=True)
class Secret:
    _value: str = field(repr=False)

    def reveal(self) -> str:
        return self._value

    def fingerprint(self) -> str:
        return "…" + self._value[-4:] if len(self._value) >= 8 else "…"

    def __str__(self) -> str:
        return "Secret(****)"

    __repr__ = __str__


def _decode_key(raw: str) -> bytes:
    key = base64.b64decode(raw)
    if len(key) != 32:
        raise ValueError("secrets keys must be 32 bytes (base64)")
    return key


def keyring() -> tuple[str, dict[str, bytes]]:
    """(current key id, {key id: key}) from configuration."""
    s = get_settings()
    keys: dict[str, bytes] = {}
    for item in filter(None, (p.strip() for p in s.secrets_old_keys.split(","))):
        key_id, _, raw = item.partition("=")
        keys[key_id] = _decode_key(raw)
    if s.secrets_key:
        keys[s.secrets_key_id] = _decode_key(s.secrets_key)
    elif s.env == "local":
        log.warning("INPROOM_SECRETS_KEY not set: using the local development key (never use outside local)")
        keys[s.secrets_key_id] = _LOCAL_DEV_KEY
    else:
        raise RuntimeError("INPROOM_SECRETS_KEY is required outside the local environment")
    return s.secrets_key_id, keys


def encrypt(secret: Secret, aad: bytes) -> tuple[str, bytes, bytes]:
    key_id, keys = keyring()
    nonce = os.urandom(12)
    return key_id, nonce, AESGCM(keys[key_id]).encrypt(nonce, secret.reveal().encode(), aad)


def decrypt(key_id: str, nonce: bytes, ciphertext: bytes, aad: bytes) -> Secret:
    _, keys = keyring()
    key = keys.get(key_id)
    if key is None:
        raise VaultError(f"unknown key id {key_id!r}")
    try:
        return Secret(AESGCM(key).decrypt(nonce, ciphertext, aad).decode())
    except InvalidTag as exc:
        raise VaultError("secret failed integrity check") from exc


def keyed_hash(secret: Secret, purpose: str) -> str:
    """Identifies a secret without showing any part of it. Keyed, because it is stored: a plain hash would let
    whoever reads the database test guesses. `purpose` keeps hashes of different uses and tenants apart."""
    current, keys = keyring()
    key = hashlib.sha256(b"inproom:keyed-hash:" + keys[current]).digest()
    return hmac.new(key, f"{purpose}:{secret.reveal()}".encode(), hashlib.sha256).hexdigest()
