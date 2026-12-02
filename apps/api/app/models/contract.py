"""The provider-independent model contract (INPROOM-234 / story INPROOM-37): pure types, no I/O.

Application code builds a `Request` and receives a typed result; an adapter turns a `Request` into one
provider call and returns a `Completion`, or raises a `ModelError`. Only what every provider honours is here:
sampling parameters and forced tool choice are not, and tools are reserved for the scoped broker (INPROOM-44).
"""

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

Location = Literal["cloud", "local"]
# schema: the provider constrains the output to a JSON schema; json: to JSON; none: neither.
StructuredOutput = Literal["schema", "json", "none"]
FinishReason = Literal["stop", "length", "refusal"]


@dataclass(frozen=True)
class Message:
    role: Literal["system", "user", "assistant"]
    text: str


@dataclass(frozen=True)
class OutputSchema:
    name: str
    schema: dict[str, Any]


@dataclass(frozen=True)
class Request:
    messages: tuple[Message, ...]
    max_output_tokens: int
    output: OutputSchema | None = None


@dataclass(frozen=True)
class Usage:
    """Tokens as the provider reported them. None means not reported, which is not zero."""

    input_tokens: int | None = None  # all input, cached or not
    cached_input_tokens: int | None = None  # the part read from a cache
    output_tokens: int | None = None  # all output, including reasoning
    reasoning_tokens: int | None = None  # the part spent reasoning


@dataclass(frozen=True)
class Completion:
    """One provider response, normalized. `text` is only meaningful when `finish` is `stop`."""

    text: str
    finish: FinishReason
    model: str | None  # as the provider reported it
    request_id: str | None
    usage: Usage = field(default_factory=Usage)


@dataclass(frozen=True)
class Capabilities:
    structured_output: StructuredOutput
    context_tokens: int  # input and output together
    max_output_tokens: int


@dataclass(frozen=True)
class ModelRef:
    """One configured model. `name` is the deployment's own name for it."""

    name: str
    adapter: str
    model: str
    location: Location
    capabilities: Capabilities
    region: str | None = None  # the operator's label; None: not labelled
    max_concurrent: int | None = None  # None: no limit
    price: tuple[float, float, str] | None = (
        None  # per million input and output tokens, currency; an estimate
    )


class Adapter(Protocol):
    ref: ModelRef

    def complete(self, request: Request, timeout: float) -> Completion:
        """One provider call, within `timeout` seconds in all. Raises ModelError, never a provider's own
        error. Never retries: the gateway owns the deadline and the attempts."""


class ModelError(Exception):
    """Messages are shown to users and logged: they never carry prompt, output or credential text."""

    code = "MODEL_ERROR"
    status = 502
    retryable = False
    falls_back = False  # may the gateway try the next model?

    def __init__(self, detail: str = "", retry_after: int | None = None):
        super().__init__(detail or self.code)
        self.detail = detail
        self.retry_after = retry_after
        self.attempts: list[Attempt] = []


class ModelNotConfigured(ModelError):
    code, status = "MODEL_NOT_CONFIGURED", 503


class ModelPolicyDenied(ModelError):
    code, status = "MODEL_POLICY_DENIED", 403


class ModelUnsupportedCapability(ModelError):
    code, status = "MODEL_UNSUPPORTED_CAPABILITY", 422


class ModelContextTooLarge(ModelError):
    code, status = "MODEL_CONTEXT_TOO_LARGE", 422


class ModelRefused(ModelError):
    code, status = "MODEL_REFUSED", 422


class ModelOutputTruncated(ModelError):
    code = "MODEL_OUTPUT_TRUNCATED"


class ModelOutputInvalid(ModelError):
    code, retryable = "MODEL_OUTPUT_INVALID", True


class ModelRequestRejected(ModelError):
    code = "MODEL_REQUEST_REJECTED"


class ModelCredentialInvalid(ModelError):
    code, status = "MODEL_CREDENTIAL_INVALID", 503


class ModelKeyUnavailable(ModelError):
    """The project's own key is revoked, or not granted for this model. Never falls back (INPROOM-241)."""

    code, status = "MODEL_KEY_UNAVAILABLE", 503


class ModelSecretUnavailable(ModelError):
    """The KMS cannot be used now. Not the provider's fault, so it never falls back."""

    code, status, retryable = "SECRET_STORE_UNAVAILABLE", 503, True


class ModelSecretUnreadable(ModelError):
    code, status = "SECRET_INTEGRITY", 500


class ModelLedgerUnavailable(ModelError):
    """The attempt could not be put on record, so it was not sent (INPROOM-255)."""

    code, status, retryable = "MODEL_LEDGER_UNAVAILABLE", 503, True


class ModelRateLimited(ModelError):
    code, status, retryable = "MODEL_RATE_LIMITED", 503, True


class ModelOverloaded(ModelError):
    code, status, retryable, falls_back = "MODEL_OVERLOADED", 503, True, True


class ModelBusy(ModelError):
    """At its capacity limit: not an outage. Falls back to another model the project may use."""

    code, status, retryable, falls_back = "MODEL_BUSY", 503, True, True


class ModelUnavailable(ModelError):
    code, status, retryable, falls_back = "MODEL_UNAVAILABLE", 503, True, True


class ModelTimeout(ModelError):
    code, status, retryable, falls_back = "MODEL_TIMEOUT", 504, True, True


@dataclass(frozen=True)
class Attempt:
    """One provider call as it is recorded: outcomes and counts, never text."""

    number: int
    ref: ModelRef
    outcome: str  # SUCCEEDED or a ModelError code
    latency_ms: int
    completion: Completion | None = field(default=None, repr=False)  # for hashes and usage; never stored
