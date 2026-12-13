"""The model API (INPROOM-236 / story INPROOM-37): run a task; list tasks, models and the project's calls.

A run checks access, policy and evidence before anything is sent, and calls the model OUTSIDE any database
transaction. Every attempt is recorded in `model_calls`, whether the run succeeds or not: metadata and hashes,
never prompt or answer text. The exception is the Idempotency-Key store, which keeps the response for 24 hours
so that a retry does not call, and bill, the model twice. Before an answer is served, the first time or again,
everything the model was given must still be visible to the project.
"""

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from types import SimpleNamespace
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Body, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import Connection, and_, insert, select, tuple_

from app import audit
from app.api_errors import ApiError, conflict
from app.auth import CurrentPrincipal, Principal
from app.authz import authorize
from app.config import get_settings
from app.content.embeddings import embedder_allowed
from app.db import tenant_session
from app.db_schema import model_attempts, model_calls, source_objects, source_revisions
from app.idempotency import (
    complete,
    replay_or_claim,
    request_fingerprint,
    validate_key,
)
from app.models import evaluation, gateway, tasks
from app.models.contract import (
    Attempt,
    ModelError,
    ModelKeyUnavailable,
    ModelLedgerUnavailable,
    ModelNotConfigured,
    ModelPolicyDenied,
)
from app.models.contract import Request as ModelRequest
from app.models.policy import Effective, Why, refusal
from app.models.registry import get_models, route
from app.modules import model_budget, model_capacity
from app.modules.knowledge import Citation, Evidence, RetrieveRequest, retrieve
from app.modules.model_broker import Broker, KeyUse, key_use, load_grants
from app.modules.model_policy import defaults, effective
from app.modules.settings import current_settings

router = APIRouter(tags=["models"])
log = logging.getLogger(__name__)
PROBLEM = {"description": "problem+json"}
BASE = "/v1/projects/{project_id}/models"


@dataclass(frozen=True)
class Versions:
    """What a call ran under (INPROOM-255)."""

    prompt_sha256: str
    route: str
    settings: int
    model_defaults: int  # 0: the tenant never set them
    budget: int  # the tenant ceiling's version; 0: never set (INPROOM-256)

    def out(self) -> "VersionsOut":
        return VersionsOut(
            prompt_sha256=self.prompt_sha256,
            route=self.route,
            settings=self.settings,
            model_defaults=self.model_defaults,
            budget=self.budget,
        )

    def columns(self) -> dict[str, Any]:
        return {
            "prompt_sha256": self.prompt_sha256,
            "route_version": self.route,
            "settings_version": self.settings,
            "defaults_version": self.model_defaults,
            "budget_version": self.budget,
        }


class VersionsOut(BaseModel):
    prompt_sha256: str  # of the task's prompt and output type
    route: str  # of the models the task tries and their order
    settings: int  # the project settings version
    model_defaults: int  # the tenant model defaults version; 0: never set
    budget: int  # the tenant ceiling's version; 0: never set. Limits are checked again at every attempt


class CitedItem(Citation):
    title: str


class UsageOut(BaseModel):
    """Tokens as the provider reported them. Null: not reported, which is not zero."""

    input_tokens: int | None
    cached_input_tokens: int | None
    output_tokens: int | None
    reasoning_tokens: int | None


class AttemptOut(BaseModel):
    attempt: int
    model: str
    outcome: str  # SUCCEEDED or an error code
    latency_ms: int


class ModelUsed(BaseModel):
    name: str
    adapter: str
    location: Literal["cloud", "local"]
    requested: str
    reported: str | None  # as the provider reported it


class TaskResult(BaseModel):
    call_id: uuid.UUID
    task: str
    prompt_version: str
    status: Literal["answered", "insufficient_evidence"]
    answer: str | None
    citations: list[CitedItem]  # what the answer relies on; each resolves through POST /provenance/resolve
    evidence: Evidence  # the retrieval's verdict: when insufficient, no model was called
    given: list[Citation]  # everything the model was given
    degraded: list[str]
    # why semantic retrieval was skipped (INPROOM-272): policy, key (no usable embedding key), unavailable
    degraded_reason: Literal["policy", "key", "unavailable"] | None = None
    redactions: dict[str, int]  # secrets removed before sending, by type
    finish_reason: str | None
    model: ModelUsed | None
    usage: UsageOut | None  # of the answering attempt
    latency_ms: int  # of all attempts
    attempts: list[AttemptOut]
    versions: VersionsOut | None  # null when the call was refused before a model was chosen


class TaskInfo(BaseModel):
    name: str
    prompt_version: str
    description: str
    requires: list[str]
    max_output_tokens: int
    timeout_seconds: float
    prompt_sha256: str
    route: list[str]  # the models it tries, in order, before policy, regions and keys (INPROOM-255)
    route_version: str


class ModelInfo(BaseModel):
    name: str
    adapter: str
    model: str
    location: Literal["cloud", "local"]
    structured_output: str
    context_tokens: int
    max_output_tokens: int
    region: str | None
    allowed: bool  # by this project's model policy and regions
    reason: Why | None  # why not
    max_concurrent: int | None
    state: Literal["ready", "busy", "down"]  # now, across all API processes
    key: KeyUse  # which key this project's calls to it use; `unavailable`: it cannot run
    evaluations: dict[
        str, Literal["passed", "failed", "none"]
    ]  # per task, for its current prompt (INPROOM-257)


class EmbedderInfo(BaseModel):
    """The deployment's one embedder, for this project (INPROOM-267)."""

    provider: str  # local (built in) or openai-compatible
    model: str  # grant a key for this name to embed on the project's own account
    location: str  # local: built in or on-site; cloud
    region: str | None
    allowed: bool  # by the project's model policy and regions
    key: Literal["customer", "deployment", "none", "unavailable"]
    reason: Literal["policy", "region", "key"] | None  # why the project cannot use it, when it cannot


class ModelList(BaseModel):
    model_policy: str  # as the project chose it
    effective_policy: str  # after the tenant's default
    effective_regions: list[str]  # empty: no restriction
    tasks: list[TaskInfo]
    models: list[ModelInfo]  # in fallback order
    embedder: EmbedderInfo


class CallInfo(BaseModel):
    id: int
    call_id: uuid.UUID
    attempt: int
    task: str
    prompt_version: str
    model_name: str
    adapter: str
    location: str
    region: str | None
    model_requested: str
    model_reported: str | None
    provider_request_id: str | None
    outcome: str
    finish_reason: str | None
    input_tokens: int | None
    cached_input_tokens: int | None
    output_tokens: int | None
    reasoning_tokens: int | None
    latency_ms: int
    input_sha256: str
    output_sha256: str | None
    citations: list[Citation]  # without items that are no longer visible
    citations_withheld: int
    key_id: uuid.UUID | None  # the customer key that was used, if any
    key_version: int | None
    actor: str
    trace_id: str | None
    created_at: datetime
    prompt_sha256: str | None  # null: recorded before INPROOM-255
    route_version: str | None
    settings_version: int | None
    defaults_version: int | None
    reserved_tokens: int | None  # null: recorded before INPROOM-256
    charged_tokens: int | None  # counted against the budgets
    budget_version: int | None


class UnfinishedAttempt(BaseModel):
    """Sent, or about to be, with no result on record: still running, or its process stopped. A stopped one
    may have been billed."""

    call_id: uuid.UUID
    attempt: int
    task: str
    model_name: str
    actor: str
    trace_id: str | None
    started_at: datetime
    reserved_tokens: int  # stays counted against the budgets


class CallList(BaseModel):
    items: list[CallInfo]
    next: int | None  # pass as ?before= for older calls
    unfinished: list[UnfinishedAttempt]  # the newest 100, on the first page only


def _api_error(
    exc: ModelError, call_id: uuid.UUID | None = None, versions: "Versions | None" = None
) -> ApiError:
    waits = (exc.status == 503 and exc.retryable) or (exc.status == 429 and exc.retry_after)
    headers = {"Retry-After": str(exc.retry_after or 30)} if waits else {}
    extra: dict[str, Any] = {"retryable": exc.retryable, "attempts": len(exc.attempts)}
    if call_id:
        extra["call_id"] = str(call_id)
    if versions:  # INPROOM-264: what the failed call ran under
        extra["versions"] = versions.out().model_dump(mode="json")
    return ApiError(exc.status, exc.code, "Model call failed", exc.detail, headers=headers, **extra)


def _ref(c: Any) -> dict[str, Any]:
    return {k: c[k] for k in ("kind", "source_id", "external_id", "seq", "anchor")}


def _shown(conn: Connection, project_id: uuid.UUID, refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The references whose item is visible now and whose revision still exists."""
    from app.content.visibility import visible

    if not refs:
        return []
    o, r = source_objects, source_revisions
    wanted = {(x["kind"], uuid.UUID(str(x["source_id"])), x["external_id"], x["seq"]) for x in refs}
    key = (o.c.source_kind, o.c.source_id, o.c.external_id, r.c.seq)
    found = conn.execute(
        select(*key)
        .join(r, r.c.object_id == o.c.id)
        .where(visible(conn, project_id), tuple_(*key).in_(list(wanted)))
    ).all()
    ok = {(k, str(s), e, n) for k, s, e, n in found}
    return [x for x in refs if (x["kind"], str(x["source_id"]), x["external_id"], x["seq"]) in ok]


def _still_visible(conn: Connection, project_id: uuid.UUID, given: list[dict[str, Any]]) -> None:
    if len(_shown(conn, project_id, given)) != len(given):
        raise conflict(
            "MODEL_EVIDENCE_CHANGED",
            "Something this answer was based on is no longer visible to the project. Ask again with a new "
            "Idempotency-Key",
        )


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _record(
    request: Request,
    principal: Principal,
    project_id: uuid.UUID,
    call_id: uuid.UUID,
    task: tasks.Task,
    sent: ModelRequest | None,
    attempts: list[Attempt] | tuple[Attempt, ...],
    citations: list[dict[str, Any]],
    outcome: str,
    broker: Broker,
    versions: Versions | None = None,
    reservations: dict[int, model_budget.Reservation] | None = None,
) -> None:
    """One row per attempt, in a transaction of its own: kept even when the run fails afterwards."""
    usage = attempts[-1].completion.usage if attempts and attempts[-1].completion else None
    charges = {a.number: _charge(a, broker, reservations) for a in attempts}
    summary = {  # telemetry (INPROOM-237): never the question, the evidence or the answer
        "call_id": str(call_id),
        "task": task.name,
        "outcome": outcome,
        "attempts": [f"{a.ref.name}:{a.outcome}" for a in attempts],
        "keys": [f"{k[0]}:{k[1]}" if k else None for k in map(broker.key_of, attempts)],  # id and version
        "input_tokens": usage.input_tokens if usage else None,
        "output_tokens": usage.output_tokens if usage else None,
        "ms": sum(a.latency_ms for a in attempts),
        "prompt": versions.prompt_sha256[:12] if versions else None,
        "route": versions.route if versions else None,
        "charged": sum(charges.values()),  # tokens counted against the budgets (INPROOM-256)
    }
    log.info("model task project=%s %s", project_id, json.dumps(summary))
    if not attempts:
        return
    input_sha = _sha(json.dumps([[m.role, m.text] for m in (sent.messages if sent else ())]))
    rows, settled = [], []
    for a in attempts:
        done = a.completion
        usage = done.usage if done else None
        key = broker.key_of(a)
        held = (reservations or {}).get(a.number)
        charged = charges[a.number]
        if held:
            settled.append((held, charged))
        rows.append(
            {
                "tenant_id": principal.tenant_id,
                "project_id": project_id,
                "call_id": call_id,
                "attempt": a.number,
                "task": task.name,
                "prompt_version": task.prompt_version,
                "model_name": a.ref.name,
                "adapter": a.ref.adapter,
                "location": a.ref.location,
                "region": a.ref.region,
                "model_requested": a.ref.model,
                "model_reported": done.model if done else None,
                "provider_request_id": done.request_id if done else None,
                "outcome": a.outcome,
                "finish_reason": done.finish if done else None,
                "input_tokens": usage.input_tokens if usage else None,
                "cached_input_tokens": usage.cached_input_tokens if usage else None,
                "output_tokens": usage.output_tokens if usage else None,
                "reasoning_tokens": usage.reasoning_tokens if usage else None,
                "latency_ms": a.latency_ms,
                "input_sha256": input_sha,
                "output_sha256": _sha(done.text) if done and done.finish == "stop" else None,
                "citations": citations if a.outcome == "SUCCEEDED" else [],
                "key_id": key[0] if key else None,
                "key_version": key[1] if key else None,
                "actor": principal.user_id,
                "trace_id": getattr(request.state, "trace_id", None),
            }
            | (versions.columns() if versions else {})
            | {"reserved_tokens": held.tokens if held else 0, "charged_tokens": charged}
        )
    with tenant_session(principal.tenant_id) as conn:  # the ledger and the settlement, together
        conn.execute(insert(model_calls), rows)
        for held, charged in settled:
            model_budget.settle(conn, principal.tenant_id, project_id, held.month, held.tokens, charged)


def _charge(a: Attempt, broker: Broker, reservations: dict[int, model_budget.Reservation] | None) -> int:
    held = (reservations or {}).get(a.number)
    if not held:
        return 0
    usage = a.completion.usage if a.completion else None
    return model_budget.charge(
        held.tokens,
        broker.was_sent(a),
        usage.input_tokens if usage else None,
        usage.output_tokens if usage else None,
    )


def _releaser(
    principal: Principal,
    project_id: uuid.UUID,
    broker: Broker,
    reservations: dict[int, model_budget.Reservation],
):
    """An attempt that was not sent (model full or down, key unavailable) gives its reservation back at once,
    so a fallback can use it (INPROOM-259). Sent attempts settle with the ledger when the run ends."""

    def end(a: Attempt) -> None:
        held = reservations.get(a.number)
        if held is None or broker.was_sent(a):
            return
        try:
            with tenant_session(principal.tenant_id) as conn:
                model_budget.settle(conn, principal.tenant_id, project_id, held.month, held.tokens, 0)
            reservations[a.number] = model_budget.Reservation(0, held.month)  # nothing left to settle
        except Exception:  # noqa: BLE001 - it is settled with the ledger instead
            log.warning("could not release the reservation of attempt %s", a.number)

    return end


def _starter(
    request: Request,
    principal: Principal,
    project_id: uuid.UUID,
    call_id: uuid.UUID,
    task: tasks.Task,
    versions: Versions,
    reservations: dict[int, model_budget.Reservation],
):
    """Puts each attempt on record, with its reservation against the budgets, before it is sent. If either
    fails, the attempt is not sent."""

    def start(number: int, ref: Any, sent: ModelRequest) -> None:
        most = gateway.estimate_tokens(sent) + sent.max_output_tokens
        try:
            with tenant_session(principal.tenant_id) as conn:
                held = model_budget.reserve(conn, principal.tenant_id, project_id, most)
                conn.execute(
                    insert(model_attempts).values(
                        tenant_id=principal.tenant_id,
                        project_id=project_id,
                        call_id=call_id,
                        attempt=number,
                        task=task.name,
                        model_name=ref.name,
                        actor=principal.user_id,
                        trace_id=getattr(request.state, "trace_id", None),
                        reserved_tokens=most,
                        **versions.columns(),
                    )
                )
            reservations[number] = held
        except model_budget.ModelBudgetExceeded:
            raise
        except Exception:  # noqa: BLE001 - whatever failed, an attempt that is not on record is not sent
            log.error("model attempt %s of call %s could not be recorded", number, call_id)
            raise ModelLedgerUnavailable("The call could not be put on record. Retry shortly", 10) from None

    return start


@router.post(
    BASE + "/tasks/{task}",
    response_model=TaskResult,
    summary="Run a model task on the project's visible knowledge. Requires Idempotency-Key",
    responses={s: PROBLEM for s in (400, 403, 404, 409, 422, 502, 503, 504)},
)
def run_task(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    task: str,
    payload: Annotated[tasks.AnswerInput, Body()],
    idempotency_key: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    """`knowledge.answer@1`. A retry with the same key and input returns the stored answer, unless something
    it was based on is no longer visible (409 MODEL_EVIDENCE_CHANGED). With insufficient evidence no model is
    called."""
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, "artifact.propose", project_id)
        if access.project["status"] == "ARCHIVED":
            raise conflict("PROJECT_ARCHIVED", "Archived projects are read-only; restore the project first")
        policy = effective(conn, principal.tenant_id, access.project)
        settings_version = access.project["settings_version"]
        defaults_version = defaults(conn, principal.tenant_id).version
        budget_version = model_budget.ceiling(conn, principal.tenant_id)[1]
    spec = tasks.TASKS.get(task) if task in tasks.INPUTS else None  # INPROOM-306: analysis runs as a job
    if spec is None:
        raise ApiError(404, "MODEL_TASK_NOT_FOUND", "Task not found", "No such task; see GET …/models")
    if not idempotency_key:
        raise ApiError(
            400,
            "IDEMPOTENCY_KEY_REQUIRED",
            "Idempotency-Key required",
            "A retry must not call twice",
        )
    validate_key(idempotency_key)
    # the actor is part of the fingerprint: nobody is served another person's stored answer
    fingerprint = request_fingerprint(
        "POST", request.url.path, [payload.model_dump(mode="json"), principal.user_id]
    )
    stored = replay_or_claim(principal.tenant_id, idempotency_key, fingerprint)
    if stored is not None:
        with tenant_session(principal.tenant_id) as conn:
            _still_visible(conn, project_id, json.loads(stored.body)["given"])
        return stored
    with complete(principal.tenant_id, idempotency_key) as store:
        body = _answer(
            request,
            principal,
            project_id,
            spec,
            payload,
            policy,
            (settings_version, defaults_version, budget_version),
        )
        with tenant_session(principal.tenant_id) as conn:
            _still_visible(conn, project_id, body["given"])
            audit.record(
                conn,
                principal,
                "model.task.run",
                "project",
                str(project_id),
                trace_id=getattr(request.state, "trace_id", None),
                payload={k: body[k] for k in ("call_id", "task", "status")},
                project_id=project_id,
            )
            store(conn, 200, body)
    return JSONResponse(body)


class _Internal:
    """Stands in for the HTTP request when the worker runs a task: only `state.trace_id` is read."""

    def __init__(self, trace_id: str | None):
        self.state = SimpleNamespace(trace_id=trace_id)


def run_as(
    principal: Principal, project_id: uuid.UUID, task: str, payload: dict[str, Any], trace_id: str | None
) -> dict[str, Any]:
    """INPROOM-280: a process agent step runs a task as the person who started the process, with the same
    checks as POST …/models/tasks/{task}: their access now, the project's policy, budgets and evidence. No
    idempotency key: the process effect ledger makes sure a step is sent once. Raises ApiError if refused."""
    request = cast(Request, _Internal(trace_id))
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, "artifact.propose", project_id)
        if access.project["status"] == "ARCHIVED":
            raise conflict("PROJECT_ARCHIVED", "Archived projects are read-only; restore the project first")
        policy = effective(conn, principal.tenant_id, access.project)
        versions = (
            access.project["settings_version"],
            defaults(conn, principal.tenant_id).version,
            model_budget.ceiling(conn, principal.tenant_id)[1],
        )
    spec = tasks.TASKS.get(task) if task in tasks.INPUTS else None
    if spec is None:
        raise ApiError(404, "MODEL_TASK_NOT_FOUND", "Task not found", f"No task {task}")
    body = _answer(
        request, principal, project_id, spec, tasks.INPUTS[task].model_validate(payload), policy, versions
    )
    with tenant_session(principal.tenant_id) as conn:
        audit.record(
            conn,
            principal,
            "model.task.run",
            "project",
            str(project_id),
            trace_id=trace_id,
            payload={k: body[k] for k in ("call_id", "task", "status")},
            project_id=project_id,
        )
    return body


@dataclass
class Typed:
    """A typed task's output and what produced it (INPROOM-306)."""

    output: Any
    call_id: uuid.UUID
    model: str
    redactions: dict[str, int]


def run_typed(
    principal: Principal,
    project_id: uuid.UUID,
    task: tasks.Task,
    sent: ModelRequest,
    output: type[BaseModel],
    check: Any,
    permission: str,
    trace_id: str | None,
    redactions: dict[str, int] | None = None,
) -> Typed:
    """Run a task whose evidence the caller already gathered (`requirements.analyze@1` runs as a job), with
    the same checks and records as POST …/models/tasks/{task}: `permission` on the project now, its policy,
    routes, budgets, keys and the model call ledger. Raises ApiError when refused or failed."""
    request = cast(Request, _Internal(trace_id))
    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, permission, project_id)
        if access.project["status"] == "ARCHIVED":
            raise conflict("PROJECT_ARCHIVED", "Archived projects are read-only; restore the project first")
        policy = effective(conn, principal.tenant_id, access.project)
        settings = (
            access.project["settings_version"],
            defaults(conn, principal.tenant_id).version,
            model_budget.ceiling(conn, principal.tenant_id)[1],
        )
    call_id = uuid.uuid4()
    broker = Broker(partial(tenant_session, principal.tenant_id), principal.tenant_id, project_id, trace_id)
    versions: Versions | None = None
    try:
        models = get_models()
        if not models:
            raise ModelNotConfigured("No model is configured for this deployment")
        models, route_version = route(task.name, models)
        versions = Versions(task.prompt_sha256, route_version, *settings)
        if not any(gateway.allowed(policy, m.ref) for m in models):
            raise ModelPolicyDenied(gateway.denial(models, policy))
        mine = broker.adapters(models, policy)
    except ModelError as exc:
        raise _denied(request, principal, project_id, exc, call_id, versions) from None
    reservations: dict[int, model_budget.Reservation] = {}
    try:
        result = gateway.run(
            mine,
            policy,
            sent,
            output,
            timeout=task.timeout_seconds,
            check=check,
            on_start=_starter(request, principal, project_id, call_id, task, versions, reservations),
            on_attempt=_releaser(principal, project_id, broker, reservations),
        )
    except ModelError as exc:
        _record(
            request, principal, project_id, call_id, task, sent, exc.attempts, [], exc.code, broker, versions,
            reservations,
        )  # fmt: skip
        raise _denied(request, principal, project_id, exc, call_id, versions) from None
    _record(
        request, principal, project_id, call_id, task, sent, result.attempts, [], "succeeded", broker,
        versions, reservations,
    )  # fmt: skip
    found = dict(redactions or {})
    if broker.redacted:
        found["MODEL_KEY"] = broker.redacted
    return Typed(result.output, call_id, result.ref.name, found)


def _answer(
    request: Request,
    principal: Principal,
    project_id: uuid.UUID,
    task: tasks.Task,
    payload: tasks.AnswerInput,
    policy: Effective,
    settings: tuple[int, int, int],
) -> dict[str, Any]:
    call_id = uuid.uuid4()
    trace_id = getattr(request.state, "trace_id", None)
    broker = Broker(partial(tenant_session, principal.tenant_id), principal.tenant_id, project_id, trace_id)
    versions: Versions | None = None
    try:
        models = get_models()
        if not models:
            raise ModelNotConfigured("No model is configured for this deployment")
        models, route_version = route(task.name, models)
        versions = Versions(task.prompt_sha256, route_version, *settings)
        if not any(gateway.allowed(policy, m.ref) for m in models):
            raise ModelPolicyDenied(gateway.denial(models, policy))
        mine = broker.adapters(models, policy)
    except ModelError as exc:
        raise _denied(request, principal, project_id, exc, call_id, versions) from None
    question, _ = tasks.scrub(payload.question)  # the embedding provider does not get secrets either
    # A remote embedder is a model too (INPROOM-238). Retrieval embeds the question on the project's own key,
    # or falls back to keywords (INPROOM-266).
    local = embedder_allowed(policy)
    found = retrieve(
        request,
        principal,
        project_id,
        RetrieveRequest(
            query=question[:2000],
            mode="hybrid" if local else "keyword",
            top_k=tasks.EVIDENCE_ITEMS,
            kinds=payload.kinds,
        ),
    )
    given = [h.citation.model_dump(mode="json") for h in found.items]
    body: dict[str, Any] = {
        "call_id": call_id,
        "task": task.name,
        "prompt_version": task.prompt_version,
        "status": "insufficient_evidence",
        "answer": None,
        "citations": [],
        "evidence": found.evidence,
        "given": given,
        "degraded": found.degraded if local else ["semantic"],
        "degraded_reason": found.degraded_reason if local else "policy",
        "redactions": {},
        "finish_reason": None,
        "model": None,
        "usage": None,
        "latency_ms": 0,
        "attempts": [],
        "versions": versions.out(),
    }
    reservations: dict[int, model_budget.Reservation] = {}
    if found.evidence.status == "sufficient":
        sent, redactions = tasks.answer_request(
            payload.question, [{"title": h.title, "context": h.context, "text": h.text} for h in found.items]
        )
        try:
            result = gateway.run(
                mine,
                policy,
                sent,
                tasks.AnswerOutput,
                timeout=task.timeout_seconds,
                check=tasks.answer_check(len(given)),
                on_start=_starter(request, principal, project_id, call_id, task, versions, reservations),
                on_attempt=_releaser(principal, project_id, broker, reservations),
            )
        except ModelError as exc:
            _record(
                request,
                principal,
                project_id,
                call_id,
                task,
                sent,
                exc.attempts,
                [],
                exc.code,
                broker,
                versions,
                reservations,
            )
            raise _denied(request, principal, project_id, exc, call_id, versions) from None
        used = [found.items[n - 1] for n in sorted(set(result.output.citations))]
        if broker.redacted:
            redactions["MODEL_KEY"] = broker.redacted
        cited = [h.citation.model_dump(mode="json") for h in used]
        _record(
            request,
            principal,
            project_id,
            call_id,
            task,
            sent,
            result.attempts,
            cited,
            result.output.status,
            broker,
            versions,
            reservations,
        )
        body |= {
            "status": result.output.status,
            "answer": result.output.answer or None,
            "citations": [c | {"title": h.title} for c, h in zip(cited, used, strict=True)],
            "redactions": redactions,
            "finish_reason": result.completion.finish,
            "model": ModelUsed(
                name=result.ref.name,
                adapter=result.ref.adapter,
                location=result.ref.location,
                requested=result.ref.model,
                reported=result.completion.model,
            ),
            "usage": UsageOut(**vars(result.completion.usage)),
            "latency_ms": sum(a.latency_ms for a in result.attempts),
            "attempts": [
                AttemptOut(attempt=a.number, model=a.ref.name, outcome=a.outcome, latency_ms=a.latency_ms)
                for a in result.attempts
            ],
        }
    else:
        _record(request, principal, project_id, call_id, task, None, (), [], body["status"], broker, versions)
    return TaskResult(**body).model_dump(mode="json")


def _denied(
    request: Request,
    principal: Principal,
    project_id: uuid.UUID,
    exc: ModelError,
    call_id: uuid.UUID,
    versions: "Versions | None" = None,
) -> ApiError:
    if isinstance(exc, ModelPolicyDenied | ModelKeyUnavailable | model_budget.ModelBudgetExceeded):
        audit.record_denied(
            principal,
            "model.task.run",
            "project",
            str(project_id),
            trace_id=getattr(request.state, "trace_id", None),
            reason=exc.detail,
            project_id=project_id,
        )
    return _api_error(exc, call_id, versions)


def _embedder_info(policy: Effective, grants: dict[str, dict[str, Any]], stopped: bool) -> EmbedderInfo:
    from app.content.embeddings import embedder_refusal
    from app.modules.embedding_keys import decide

    s, choice = get_settings(), decide(grants)
    builtin = s.embedding_provider == "local"
    why = embedder_refusal(policy)
    return EmbedderInfo(
        provider=s.embedding_provider,
        model=s.embedding_model,
        location="local" if builtin or s.embedding_location == "local" else "cloud",
        region=None if builtin else s.embedding_region,
        allowed=why is None,
        key=choice.use,
        reason=why or ("key" if choice.use == "unavailable" or stopped else None),
    )


def _state(m: Any, states: dict[str, tuple[int, bool]]) -> Literal["ready", "busy", "down"]:
    in_use, down = states.get(model_capacity.key(m.ref, m.base_url), (0, False))
    if down:
        return "down"
    return "busy" if m.ref.max_concurrent is not None and in_use >= m.ref.max_concurrent else "ready"


@router.get(
    BASE,
    response_model=ModelList,
    summary="The tasks, and the configured models with what they can do and whether policy allows them",
    responses={404: PROBLEM, 503: PROBLEM},
)
def list_models(request: Request, principal: CurrentPrincipal, project_id: uuid.UUID) -> ModelList:
    from app.content.embed import stopped_on_key  # the job module needs the worker: imported on use

    with tenant_session(principal.tenant_id) as conn:
        access = authorize(conn, principal, request, "project.read", project_id)
        policy = effective(conn, principal.tenant_id, access.project)
        chosen = current_settings(conn, principal.tenant_id, access.project).settings.model_policy
        grants = load_grants(conn, project_id)
        stopped = stopped_on_key(conn, project_id) is not None
    try:
        models = get_models()
        embedder = _embedder_info(policy, grants, stopped)
        routes = {t.name: route(t.name, models) for t in tasks.TASKS.values()}
    except ModelError as exc:
        raise _api_error(exc) from None
    states = model_capacity.states()
    return ModelList(
        model_policy=chosen,
        effective_policy=policy.policy,
        effective_regions=list(policy.regions),
        tasks=[
            TaskInfo(
                name=t.name,
                prompt_version=t.prompt_version,
                description=t.description,
                requires=list(t.requires),
                max_output_tokens=t.max_output_tokens,
                timeout_seconds=t.timeout_seconds,
                prompt_sha256=t.prompt_sha256,
                route=[m.ref.name for m in routes[t.name][0]],
                route_version=routes[t.name][1],
            )
            for t in tasks.TASKS.values()
        ],
        models=[
            ModelInfo(
                name=r.name,
                adapter=r.adapter,
                model=r.model,
                location=r.location,
                structured_output=r.capabilities.structured_output,
                context_tokens=r.capabilities.context_tokens,
                max_output_tokens=r.capabilities.max_output_tokens,
                region=r.region,
                allowed=gateway.allowed(policy, r),
                reason=refusal(policy, r.location, r.region),
                max_concurrent=r.max_concurrent,
                state=_state(m, states),
                key=key_use(m, grants),
                evaluations={t: evaluation.status(t, r) for t in tasks.TASKS},
            )
            for m in models
            for r in [m.ref]
        ],
        embedder=embedder,
    )


@router.get(
    BASE + "/calls",
    response_model=CallList,
    summary="The project's model calls, one row per attempt, newest first: metadata, never text",
    responses={404: PROBLEM},
)
def list_calls(
    request: Request,
    principal: CurrentPrincipal,
    project_id: uuid.UUID,
    before: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> CallList:
    m = model_calls
    with tenant_session(principal.tenant_id) as conn:
        authorize(conn, principal, request, "audit.read", project_id)
        stmt = select(m).where(and_(m.c.project_id == project_id, *([m.c.id < before] if before else [])))
        rows = [dict(r) for r in conn.execute(stmt.order_by(m.c.id.desc()).limit(limit + 1)).mappings()]
        more, rows = len(rows) > limit, rows[:limit]
        shown = _shown(conn, project_id, [c for r in rows for c in r["citations"]])
        unfinished = [] if before else _unfinished(conn, project_id)
    visible = {json.dumps(_ref(c), sort_keys=True) for c in shown}
    items = []
    for r in rows:
        cited = [c for c in r["citations"] if json.dumps(_ref(c), sort_keys=True) in visible]
        withheld = len(r["citations"]) - len(cited)
        items.append(CallInfo(**r | {"citations": cited, "citations_withheld": withheld}))
    return CallList(items=items, next=rows[-1]["id"] if more else None, unfinished=unfinished)


def _unfinished(conn: Connection, project_id: uuid.UUID) -> list[UnfinishedAttempt]:
    a, m = model_attempts, model_calls
    done = select(m.c.id).where(m.c.call_id == a.c.call_id, m.c.attempt == a.c.attempt).exists()
    stmt = select(a).where(a.c.project_id == project_id, ~done).order_by(a.c.id.desc()).limit(100)
    return [UnfinishedAttempt(**r) for r in conn.execute(stmt).mappings()]
