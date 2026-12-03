"""The deployment's configured models (INPROOM-235). Customer keys and per-project providers: INPROOM-38, 39.

INPROOM_MODELS is a JSON list, in fallback order:
  [{"name": "main", "adapter": "anthropic", "model": "...", "location": "cloud",
    "base_url": "https://api.anthropic.com/v1", "api_key_env": "INPROOM_MODEL_KEY_MAIN",
    "structured_output": "schema", "context_tokens": 200000, "max_output_tokens": 16000}]
Keys are named, never written there. `location` decides what `local_only` projects may reach, so it is not
just a label: cloud and local models have separate egress allowlists, and the local one is empty by default.
"""

import hashlib
import json
import os
from collections.abc import Sequence
from functools import lru_cache
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from app.config import get_settings
from app.connectors.egress import EgressDenied, validate_base_url
from app.models.adapters import Anthropic, OpenAICompatible
from app.models.contract import Adapter, Capabilities, ModelNotConfigured, ModelRef
from app.models.policy import REGION
from app.models.tasks import TASKS

ADAPTERS = {"openai-compatible": OpenAICompatible, "anthropic": Anthropic}


class Price(BaseModel):
    """For estimates only (INPROOM-256): limits are tokens."""

    model_config = ConfigDict(extra="forbid")
    input_per_mtok: float = Field(ge=0)
    output_per_mtok: float = Field(ge=0)
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")


class ModelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", protected_namespaces=())
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,59}$")
    adapter: Literal["openai-compatible", "anthropic"]
    model: str = Field(min_length=1, max_length=200)
    location: Literal["cloud", "local"]
    base_url: str
    api_key_env: str | None = Field(default=None, pattern=r"^INPROOM_MODEL_KEY_[A-Z0-9_]+$")
    structured_output: Literal["schema", "json", "none"] = "schema"
    context_tokens: int = Field(ge=1000)
    max_output_tokens: int = Field(ge=100)
    region: str | None = Field(default=None, pattern=REGION)
    max_concurrent: int | None = Field(default=None, ge=1, le=10_000)
    price: Price | None = None


def parse(raw: str) -> list[tuple[ModelConfig, str]]:
    """Each model with its validated base URL. Raises ModelNotConfigured, naming the model and the field but
    never a value."""
    if not raw.strip():
        return []
    try:
        configs = TypeAdapter(list[ModelConfig]).validate_json(raw)
    except ValidationError as exc:
        where = sorted({".".join(map(str, e["loc"])) or "JSON" for e in exc.errors(include_input=False)})
        raise ModelNotConfigured(f"INPROOM_MODELS is not valid: {', '.join(where)[:300]}") from None
    settings = get_settings()
    out: list[tuple[ModelConfig, str]] = []
    for c in configs:
        if any(other.name == c.name for other, _ in out):
            raise ModelNotConfigured(f"Two models are called {c.name}")
        if c.adapter == "anthropic" and c.structured_output == "json":
            raise ModelNotConfigured(f"Model {c.name}: the anthropic adapter has no plain JSON mode")
        hosts = settings.model_allowed_hosts if c.location == "cloud" else settings.model_local_allowed_hosts
        try:
            base = validate_base_url(c.base_url, hosts, f"{c.location} model")
        except EgressDenied:
            raise ModelNotConfigured(
                f"Model {c.name}: base_url is not allowed for a {c.location} model"
            ) from None
        out.append((c, base))
    _check_embedding_name(out, settings)
    return out


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _check_embedding_name(models: list[tuple[ModelConfig, str]], settings: Any) -> None:
    """Key grants name models, and the embedder by INPROOM_EMBEDDING_MODEL (INPROOM-249). A model of the same
    name at another provider address would make one grant name mean two providers, so the configuration is
    refused (INPROOM-271). The same name at the same address is one provider, and one key covers both."""
    if settings.embedding_provider != "openai-compatible" or not settings.embedding_base_url:
        return
    embedder = ("openai-compatible", _origin(settings.embedding_base_url))
    for c, base in models:
        if c.name == settings.embedding_model and (c.adapter, _origin(base)) != embedder:
            raise ModelNotConfigured(
                f"Model {c.name} has the name of INPROOM_EMBEDDING_MODEL but another provider address or "
                "adapter: a key grant could not tell them apart. Rename one of them"
            )


def build(raw: str, env: dict[str, str], transport: httpx.BaseTransport | None = None) -> list[Adapter]:
    out: list[Adapter] = []
    for c, base in parse(raw):
        key = env.get(c.api_key_env, "").strip() if c.api_key_env else None
        if c.api_key_env and not key:
            raise ModelNotConfigured(f"Model {c.name}: {c.api_key_env} is not set")
        caps = Capabilities(c.structured_output, c.context_tokens, c.max_output_tokens)
        price = (c.price.input_per_mtok, c.price.output_per_mtok, c.price.currency) if c.price else None
        ref = ModelRef(c.name, c.adapter, c.model, c.location, caps, c.region, c.max_concurrent, price)
        out.append(ADAPTERS[c.adapter](ref, base, key, transport))
    return out


@lru_cache
def get_models() -> list[Adapter]:
    return build(get_settings().models, dict(os.environ))


# ---------------------------------------------------------------- routes (INPROOM-255)


@lru_cache
def _routes(raw: str, names: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
    if not raw.strip():
        return {}
    try:
        routes = TypeAdapter(dict[str, list[str]]).validate_json(raw)
    except ValidationError:
        raise ModelNotConfigured(
            "INPROOM_MODEL_ROUTES is not valid: a JSON object of model name lists"
        ) from None
    for task, route in routes.items():
        if task not in TASKS:
            raise ModelNotConfigured(f"INPROOM_MODEL_ROUTES: unknown task {task[:80]}")
        if not route or len(set(route)) != len(route):
            raise ModelNotConfigured(f"INPROOM_MODEL_ROUTES: {task} needs at least one model, each once")
        unknown = [n for n in route if n not in names]
        if unknown:
            raise ModelNotConfigured(f"INPROOM_MODEL_ROUTES: {task} names an unknown model {unknown[0][:60]}")
    return {task: tuple(route) for task, route in routes.items()}


def route(task: str, models: Sequence[Adapter]) -> tuple[list[Adapter], str]:
    """The models `task` tries, in order, and the version of that routing. Without a route: every model, in
    the order of INPROOM_MODELS. The version changes with the route and with any model behind it."""
    routes = _routes(get_settings().model_routes, tuple(m.ref.name for m in models))
    by_name = {m.ref.name: m for m in models}
    chosen = [by_name[n] for n in routes[task]] if task in routes else list(models)
    if task in routes:  # the gate (INPROOM-257): only models that passed this task's evaluation
        from app.models import evaluation

        for m in chosen:
            if evaluation.status(task, m.ref) != "passed":
                raise ModelNotConfigured(
                    f"INPROOM_MODEL_ROUTES: {task} routes to {m.ref.name}, which has no passing evaluation "
                    "for the task's current prompt (make eval-models)"
                )
    what = [[m.ref.name, m.ref.adapter, m.ref.model, m.ref.location, m.ref.region, _base(m)] for m in chosen]
    return chosen, "r-" + hashlib.sha256(json.dumps(what).encode()).hexdigest()[:16]


def _base(m: Adapter) -> str | None:
    return getattr(m, "base_url", None)
