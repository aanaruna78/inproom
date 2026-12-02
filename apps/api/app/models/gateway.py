"""The model gateway (INPROOM-234 / story INPROOM-37): runs one request on the configured models, safely.

Before anything is sent, models the project's policy forbids are dropped, then those that lack a capability or
cannot fit the request: a failed check sends nothing. Then, within ONE deadline for the whole call:
- an unavailable, overloaded or timed-out model falls back to the next allowed one. A refusal, a rejected
  request, a rejected credential or a rate limit never does;
- output is validated here against the task's type, whatever the provider claims to enforce. Invalid output
  gets one repair on the same model; a refused or truncated answer is never read as a result.
"""

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Generic, TypeVar

from pydantic import BaseModel, ValidationError

from app.models.contract import (
    Adapter,
    Attempt,
    Completion,
    Message,
    ModelContextTooLarge,
    ModelError,
    ModelNotConfigured,
    ModelOutputInvalid,
    ModelOutputTruncated,
    ModelPolicyDenied,
    ModelRef,
    ModelRefused,
    ModelTimeout,
    ModelUnavailable,
    ModelUnsupportedCapability,
    OutputSchema,
    Request,
)
from app.models.policy import Effective, refusal

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)
MIN_ATTEMPT_SECONDS = 1.0  # with less time left, another attempt is not worth starting
SHARE_WITH_FALLBACK = 0.6  # of the time left, when another model could still be tried


@dataclass(frozen=True)
class Result(Generic[T]):
    output: T
    completion: Completion
    ref: ModelRef
    attempts: tuple[Attempt, ...]


def allowed(policy: Effective | str, ref: ModelRef) -> bool:
    return refusal(policy, ref.location, ref.region) is None


def denial(adapters: Sequence[Adapter], policy: Effective | str) -> str:
    """Which rule stands in the way, for people."""
    if all(refusal(policy, a.ref.location, a.ref.region) == "policy" for a in adapters):
        return "The project's model policy allows none of the configured models"
    return "No configured model that the project's model policy allows is in one of its regions"


def estimate_tokens(request: Request) -> int:
    """An upper-leaning estimate without any provider's tokenizer: two UTF-8 bytes per token."""
    size = sum(len(m.text.encode()) + 16 for m in request.messages)
    if request.output:
        size += len(repr(request.output.schema).encode())
    return (size + 1) // 2


def fits(request: Request, ref: ModelRef) -> bool:
    return estimate_tokens(request) + request.max_output_tokens <= ref.capabilities.context_tokens


def able(request: Request, ref: ModelRef) -> bool:
    c = ref.capabilities
    typed = request.output is None or c.structured_output != "none"
    return typed and request.max_output_tokens <= c.max_output_tokens


def candidates(adapters: Sequence[Adapter], policy: Effective | str, request: Request) -> list[Adapter]:
    if not adapters:
        raise ModelNotConfigured("No model is configured for this deployment")
    left = [a for a in adapters if allowed(policy, a.ref)]
    if not left:
        raise ModelPolicyDenied(denial(adapters, policy))
    left = [a for a in left if able(request, a.ref)]
    if not left:
        raise ModelUnsupportedCapability("No allowed model has what this task needs")
    left = [a for a in left if fits(request, a.ref)]
    if not left:
        raise ModelContextTooLarge("The request does not fit in any allowed model")
    return left


def output_schema(kind: type[BaseModel]) -> OutputSchema:
    return OutputSchema(kind.__name__, kind.model_json_schema())


def run(
    adapters: Sequence[Adapter],
    policy: Effective | str,
    request: Request,
    kind: type[T],
    *,
    timeout: float,
    check: Callable[[T], None] | None = None,
    on_attempt: Callable[[Attempt], None] | None = None,
    on_start: Callable[[int, ModelRef, Request], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> Result[T]:
    """`check` raises ValueError when output of the right type is still unacceptable (for example it cites
    something it was not given); its message goes back to the model, so it must not hold anything secret.
    `on_start(number, ref, request)` runs before each attempt is sent; if it raises, it is not sent."""
    deadline = clock() + timeout
    request = replace(request, output=output_schema(kind))
    attempts: list[Attempt] = []

    def attempt(adapter: Adapter, req: Request, seconds: float) -> tuple[Completion, T | None, str]:
        started = clock()
        done, error, output, problem = None, None, None, ""
        try:
            if on_start:
                on_start(len(attempts) + 1, adapter.ref, req)
            done = adapter.complete(req, seconds)
            if clock() > deadline:
                error = ModelTimeout("The model answered after the deadline")
            elif done.finish == "refusal":
                error = ModelRefused("The model declined this request")
            elif done.finish == "length":
                error = ModelOutputTruncated("The answer reached the output limit")
            else:
                output, problem = parse(done)
        except ModelError as exc:
            error = exc
        except Exception as exc:  # noqa: BLE001 - an adapter bug must not leak a provider's text
            log.error("model adapter %s failed: %s", adapter.ref.adapter, type(exc).__name__)
            error = ModelUnavailable("The model adapter failed")
        outcome = error.code if error else "SUCCEEDED" if output is not None else ModelOutputInvalid.code
        record(Attempt(len(attempts) + 1, adapter.ref, outcome, round((clock() - started) * 1000), done))
        if error:
            raise error from None
        return done, output, problem

    def record(a: Attempt) -> None:
        attempts.append(a)
        if on_attempt:
            on_attempt(a)

    def parse(done: Completion) -> tuple[T | None, str]:
        try:
            output = kind.model_validate_json(done.text, strict=True)
            if check:
                check(output)
            return output, ""
        except ValidationError as exc:
            found = exc.errors(include_input=False, include_url=False, include_context=False)
            return None, "; ".join(
                f"{'.'.join(map(str, e['loc'])) or 'output'}: {e['type']}" for e in found[:8]
            )
        except ValueError as exc:
            return None, str(exc)

    try:
        left = candidates(adapters, policy, request)
        error: ModelError | None = None
        for i, adapter in enumerate(left):
            remaining = deadline - clock()
            if remaining < MIN_ATTEMPT_SECONDS:
                break
            share = (
                remaining if i == len(left) - 1 else max(MIN_ATTEMPT_SECONDS, remaining * SHARE_WITH_FALLBACK)
            )
            try:
                done, output, problem = attempt(adapter, request, min(share, remaining))
            except ModelError as exc:
                if not exc.falls_back:
                    raise
                error = exc
                continue
            if output is None:
                repair = replace(request, messages=(*request.messages, *_repair(done, problem)))
                remaining = deadline - clock()
                if remaining >= MIN_ATTEMPT_SECONDS and fits(repair, adapter.ref):
                    done, output, problem = attempt(adapter, repair, remaining)
            if output is None:
                raise ModelOutputInvalid("The model's answer does not have the required form")
            return Result(output, done, adapter.ref, tuple(attempts))
        raise error or ModelTimeout("The time allowed for this request has passed")
    except ModelError as exc:
        exc.attempts = list(attempts)
        raise


def _repair(done: Completion, problem: str) -> tuple[Message, ...]:
    said = (Message("assistant", done.text),) if done.text.strip() else ()  # an empty turn is not valid input
    return (
        *said,
        Message("user", f"That answer is not valid ({problem}). Answer again with only valid JSON."),
    )
