"""KMS-backed envelope encryption (INPROOM-239 / story INPROOM-38).

Every secret is encrypted with its own random data key (AES-256-GCM), and the KMS wraps that data key. What
the secret belongs to (tenant, owner, purpose) is bound as associated data, so a row copied elsewhere does not
decrypt. A row remembers which KMS wrapped it, so changing the provider leaves older rows readable.

- `env`: the environment keyring (local development, existing deployments).
- `vault-transit`: HashiCorp Vault or OpenBao. The client follows no redirect, ignores proxies, ends within
  one time limit, and never puts the KMS's text, the token or a key in an error. The token is read on each
  use, so an agent can renew it. Unwrapped data keys are never kept.
"""

import base64
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import get_settings
from app.connectors import keyring
from app.connectors.egress import EgressDenied, validate_base_url
from app.connectors.keyring import Secret, VaultError
from app.models.contract import ModelError
from app.models.transport import Transport

_ENV_AAD = b"inproom:data-key"  # a wrapped data key can never be read as a pre-envelope secret, or vice versa
_WRAPPED = re.compile(r"(vault:v[0-9]{1,9}):[A-Za-z0-9+/=]{1,1000}")
_KEY_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")
_TOKEN = re.compile(r"[\x21-\x7e]{1,4096}")


class SecretStoreUnavailable(Exception):
    """The KMS cannot be used now (unreachable, sealed, refusing, or misconfigured). Retryable."""

    code = "SECRET_STORE_UNAVAILABLE"


class Kms(Protocol):
    name: str

    def wrap(self, data_key: bytes) -> str: ...

    def unwrap(self, wrapped: str) -> bytes: ...

    def rewrap(self, wrapped: str) -> str:
        """Under the newest key version. Returns `wrapped` itself when it already is."""
        ...

    def key_id(self, wrapped: str) -> str: ...


class EnvKms:
    name = "env"

    def wrap(self, data_key: bytes) -> str:
        key_id, nonce, ct = keyring.encrypt(Secret(base64.b64encode(data_key).decode()), _ENV_AAD)
        return f"{key_id}:{base64.b64encode(nonce + ct).decode()}"

    def unwrap(self, wrapped: str) -> bytes:
        key_id, _, raw = wrapped.rpartition(":")
        try:
            blob = base64.b64decode(raw, validate=True)
            return base64.b64decode(keyring.decrypt(key_id, blob[:12], blob[12:], _ENV_AAD).reveal())
        except ValueError:
            raise VaultError("wrapped data key is malformed") from None

    def rewrap(self, wrapped: str) -> str:
        current, _ = keyring.keyring()
        return wrapped if self.key_id(wrapped) == current else self.wrap(self.unwrap(wrapped))

    def key_id(self, wrapped: str) -> str:
        return wrapped.rpartition(":")[0]


class TransitKms:
    name = "vault-transit"

    def __init__(self) -> None:
        s = get_settings()
        if not s.kms_key or not _KEY_NAME.fullmatch(s.kms_key):
            raise SecretStoreUnavailable("INPROOM_KMS_KEY is missing or not valid")
        try:
            self._base = validate_base_url(s.kms_url or "", s.kms_allowed_hosts, "KMS")
        except EgressDenied:
            raise SecretStoreUnavailable("INPROOM_KMS_URL is missing or not allowed") from None
        self._key, self._timeout = s.kms_key, s.kms_timeout_seconds

    @staticmethod
    def _token() -> str:
        s = get_settings()
        try:
            raw = Path(s.kms_token_file).read_text() if s.kms_token_file else (s.kms_token or "")
        except (OSError, ValueError):
            raise SecretStoreUnavailable("INPROOM_KMS_TOKEN_FILE cannot be read") from None
        token = raw.strip()
        if not _TOKEN.fullmatch(token):
            raise SecretStoreUnavailable("The KMS token is missing or not valid")
        return token

    def _call(self, operation: str, key: str, body: dict[str, Any]) -> dict[str, Any]:
        transport = Transport(self._base, {"X-Vault-Token": self._token(), "X-Vault-Request": "true"})
        try:
            reply = transport.post(f"/v1/transit/{operation}/{key}", body, self._timeout)
        except ModelError:
            raise SecretStoreUnavailable("The KMS could not be reached in time") from None
        if reply.status == 400 and operation != "encrypt":
            raise VaultError("the KMS could not unwrap this data key")
        data = reply.body.get("data") if isinstance(reply.body, dict) else None
        if reply.status != 200 or not isinstance(data, dict):
            raise SecretStoreUnavailable(f"The KMS refused or failed (status {reply.status})")
        return data

    @staticmethod
    def _ciphertext(data: dict[str, Any]) -> str:
        wrapped = data.get("ciphertext")
        if not isinstance(wrapped, str) or not _WRAPPED.fullmatch(wrapped):
            raise SecretStoreUnavailable("The KMS sent a malformed reply")
        return wrapped

    @staticmethod
    def _split(wrapped: str) -> tuple[str, str]:
        """A wrapped key is stored as `name/vault:vN:...`: renaming the configured key strands no secret."""
        name, _, token = wrapped.partition("/")
        if not _KEY_NAME.fullmatch(name) or not _WRAPPED.fullmatch(token):
            raise VaultError("wrapped data key is malformed")
        return name, token

    def wrap(self, data_key: bytes) -> str:
        plaintext = base64.b64encode(data_key).decode()
        return f"{self._key}/{self._ciphertext(self._call('encrypt', self._key, {'plaintext': plaintext}))}"

    def unwrap(self, wrapped: str) -> bytes:
        name, token = self._split(wrapped)
        plaintext = self._call("decrypt", name, {"ciphertext": token}).get("plaintext")
        try:
            data_key = base64.b64decode(plaintext, validate=True) if isinstance(plaintext, str) else b""
        except ValueError:
            data_key = b""
        if len(data_key) != 32:
            raise SecretStoreUnavailable("The KMS sent a malformed reply")
        return data_key

    def rewrap(self, wrapped: str) -> str:
        name, token = self._split(wrapped)
        if name != self._key:
            return self.wrap(self.unwrap(wrapped))
        new = f"{name}/{self._ciphertext(self._call('rewrap', name, {'ciphertext': token}))}"
        return wrapped if self.key_id(new) == self.key_id(wrapped) else new

    def key_id(self, wrapped: str) -> str:
        name, token = self._split(wrapped)
        return f"{name}/{_WRAPPED.fullmatch(token).group(1)}"


PROVIDERS: dict[str, type] = {"env": EnvKms, "vault-transit": TransitKms}


def get_kms(name: str | None = None) -> Kms:
    """The configured KMS, or the one that wrapped a row. Never falls back to another one."""
    kind = PROVIDERS.get(name or get_settings().kms_provider)
    if kind is None:
        raise SecretStoreUnavailable("INPROOM_KMS_PROVIDER is not a known provider")
    return kind()


@dataclass(frozen=True)
class Sealed:
    kms_provider: str
    key_id: str
    wrapped_key: str
    nonce: bytes
    ciphertext: bytes


def seal(secret: Secret, aad: bytes) -> Sealed:
    kms = get_kms()
    data_key, nonce = AESGCM.generate_key(256), os.urandom(12)
    ciphertext = AESGCM(data_key).encrypt(nonce, secret.reveal().encode(), aad)
    wrapped = kms.wrap(data_key)
    return Sealed(kms.name, kms.key_id(wrapped), wrapped, nonce, ciphertext)


def unseal(sealed: Sealed, aad: bytes) -> Secret:
    data_key = get_kms(sealed.kms_provider).unwrap(sealed.wrapped_key)
    try:
        return Secret(AESGCM(data_key).decrypt(sealed.nonce, sealed.ciphertext, aad).decode())
    except (InvalidTag, ValueError):
        raise VaultError("secret failed integrity check") from None


def renew(sealed: Sealed, aad: bytes) -> Sealed:
    """Moved to the configured KMS and its newest key version; the same object when nothing has to change. The
    result was read back before it is returned: it may replace the only copy of the secret."""
    kms = get_kms()
    if sealed.kms_provider != kms.name:
        new = seal(unseal(sealed, aad), aad)
    else:
        wrapped = kms.rewrap(sealed.wrapped_key)
        if wrapped == sealed.wrapped_key:
            return sealed
        new = Sealed(kms.name, kms.key_id(wrapped), wrapped, sealed.nonce, sealed.ciphertext)
    unseal(new, aad)
    return new
