# Model gateway (INPROOM-37, 39, 40)

INPROOM calls language models through one contract that does not depend on any provider. A **task** (today `knowledge.answer@1`) runs on a cloud API or a local server without changing application code. Only registered tasks run: there is no arbitrary prompt over the API.

## Configure

Without `INPROOM_MODELS` no model is called, and tasks return `503 MODEL_NOT_CONFIGURED`.

| Setting | Meaning |
|---|---|
| `INPROOM_MODELS` | A JSON list of models, in **fallback order** |
| `INPROOM_MODEL_KEY_*` | The deployment's API keys. A model names its key in `api_key_env`; a key is never written in the list. Leave `api_key_env` out for a model that only customer keys use: a named key that is not set makes the whole list invalid. Customer keys: [secrets.md](secrets.md) |
| `INPROOM_MODEL_ALLOWED_HOSTS` | Where `cloud` models may be. Default: `api.openai.com,api.anthropic.com` |
| `INPROOM_MODEL_LOCAL_ALLOWED_HOSTS` | Where `local` models may be, for example `http://localhost:11434`. Default: empty |

```json
[{"name": "main", "adapter": "anthropic", "model": "claude-opus-5-5", "location": "cloud",
  "base_url": "https://api.anthropic.com/v1", "api_key_env": "INPROOM_MODEL_KEY_MAIN",
  "context_tokens": 200000, "max_output_tokens": 16000},
 {"name": "onsite", "adapter": "openai-compatible", "model": "qwen3", "location": "local",
  "base_url": "http://localhost:11434/v1", "structured_output": "json",
  "context_tokens": 32000, "max_output_tokens": 4000}]
```

- `adapter`: `openai-compatible` (chat completions: OpenAI, vLLM, Ollama) or `anthropic` (Messages API, version `2026-10-21`).
- `region` (optional): your label for where it processes data, for example `eu` or `onsite`. Projects that set regions refuse a model without one.
- `max_concurrent` (optional): calls at once, across all API processes.
- `structured_output`: `schema` (default), `json` (not for `anthropic`) or `none`. INPROOM validates the output itself either way; a task that needs typed output does not run on `none`.
- **Security: `location` decides what `local_only` projects can reach.** A model is only accepted as `local` when its host is on the local allowlist. Never put a hosted service there.
- Restart the API after a change. A wrong list gives `MODEL_NOT_CONFIGURED`, naming the model and field, never a value.

## Run a task

`POST /v1/projects/{id}/models/tasks/knowledge.answer@1` with `{"question": "…", "kinds": ["confluence"]}` (`kinds` is optional). It needs `artifact.propose` and an `Idempotency-Key`.

1. Permission, archived state and model policy are checked. Nothing has been sent yet.
2. Evidence is retrieved from the project's **visible** content ([retrieval.md](retrieval.md)). With insufficient evidence **no model is called**: `status` is `insufficient_evidence`. Retrieval syntax applies to the question: `-word` excludes.
3. Known secret shapes are removed from the question and the evidence (`redactions` counts them by type).
4. Capabilities and size are checked. Nothing is truncated silently.
5. The model answers. Its output must match the task's type, and every citation must be something it was given. One repair is allowed.
6. Everything it was given must **still** be visible, or the answer is withheld (`409 MODEL_EVIDENCE_CHANGED`). The same applies to a replay.

`GET …/models` (`project.read`) lists tasks and models. `GET …/models/calls` (`audit.read`) lists the ledger.

`requirements.analyze@1` (INPROOM-46) is not run through this route, which answers 404 `MODEL_TASK_NOT_FOUND` for it. The requirements job runs it with the same policy, routes, gate, budgets, keys and ledger: see [requirements-intake.md](requirements-intake.md).

### Project policy

| `model_policy` | Models |
|---|---|
| `local_only` | Only `local` models, and only an embedder that is built in or declared `local` ([vector-index.md](vector-index.md)). With any other, the question is not embedded and retrieval is keyword-only (`degraded: ["semantic"]`) |
| `cloud_allowed` | All |
| `tenant_default` (the default) | What the tenant admin set ([below](#regions-and-the-tenant-default)). Until then: all models this deployment configures |

`local_only` covers model tasks, indexing and search (INPROOM-238).

A project that was granted a customer key runs only on models it was granted, and on `local` models that need no key ([secrets.md](secrets.md)). Its question is embedded only on its own key for the embedding model, or on-site; otherwise retrieval is keyword-only (INPROOM-249, [vector-index.md](vector-index.md#customer-keys-inproom-249)).

### Regions and the tenant default

- **Project setting `model_regions`:** `null` uses the tenant's default, `[]` means no restriction, a list allows only models and an embedder labelled with one of them. Policy and regions must both allow it. **No label means refused**, also for on-site models. The built-in embedder is always allowed.
- **Tenant default:** `PUT /v1/tenant/model-defaults` (tenant admins, `If-Match`) with `{"policy": "local_only", "regions": ["eu"]}`. It is a default, **not a ceiling**: a project admin can still choose `cloud_allowed` or other regions.
- A change applies to the next attempt or batch, also within a run. Lifting a restriction queues the embed job.
- A request that does not send `model_regions` keeps it. Send `null` or `[]` to lift it.
- `GET …/models` shows `effective_policy`, `effective_regions`, and per model `region`, `allowed` and `reason`. The ledger has the region of each attempt.
- A label is your word: INPROOM cannot verify where a provider processes data.

## Capacity and outages

Shared by all API processes, in the database. Two short statements are added to each attempt.

- **Full:** a model at `max_concurrent` is skipped for the next model the project may use. Nothing waits in a queue. A slot is a lease: after a crash it frees itself at the call's deadline plus 30 s.
- **Down:** after 5 failures in a row (unavailable, overloaded, or timed out with at least 5 s to answer) a model is skipped for 30 s. Then one caller tries it, and the others keep skipping it until that call ends, however long it takes (INPROOM-254). Only that call decides whether the model has recovered. If its process dies, or its result cannot be recorded, its lease ends first: at its deadline plus 30 s. A refusal, rate limit, rejected key or bad request does not count.
- `GET …/models` shows `state`: `ready`, `busy` or `down`.
- If the slot table cannot be reached, calls fail. They never run without the limit.
- One tenant can fill a model's slots, and failures of one project's calls make all projects skip the model for 30 s.

## Routes per task (INPROOM-255)

`INPROOM_MODEL_ROUTES` lists, per task, the models it tries, in order: `{"knowledge.answer@1": ["onsite", "main"]}`.
- Without a route, a task tries every model in the order of `INPROOM_MODELS`, as before.
- Policy, regions, keys and capacity still filter a route per project. A route never widens where data goes.
- **A route may only name a model with a passing evaluation** for the task's current prompt ([below](#evaluation-and-the-gate-inproom-257)). A task without a route is not gated.
- A wrong route (unknown task or model, empty, a model twice, an unevaluated model) gives `MODEL_NOT_CONFIGURED` naming it, for calls and for the model list. The API still starts. Restart the API after a change.
- `GET …/models` shows each task's `route`, `route_version` and `prompt_sha256`, and each model's `evaluations`.

## What a call ran under (INPROOM-255)

Every response, and every failed call once a route is chosen, has `versions`: `prompt_sha256` (of the prompt and the output type), `route`, `settings` (the project settings version), `model_defaults` and `budget` (the tenant's versions; 0 = never set). The ledger has them per attempt. They are taken at the start of a run; limits are checked again at every attempt.

**Each attempt is recorded before it is sent** (`model_attempts`). If that fails, it is not sent: `MODEL_LEDGER_UNAVAILABLE`, without fallback. `GET …/models/calls` lists attempts without a result under `unfinished`: still running, or their process died. Such an attempt may have been billed.

## Budgets (INPROOM-256)

Limits are **tokens per calendar month (UTC)**, input plus output, all models together.
- **Tenant ceiling:** `PUT /v1/tenant/model-budget` `{"monthly_tokens": 5000000}` with `If-Match`, tenant admins only, audited. `null`: unlimited. A project cannot raise it.
- **Project budget:** `model_budget.monthly_tokens` in the project settings (project admins). A settings request that does not send it keeps it.
- **Unset is unlimited**, so an upgrade changes nothing until an admin sets a limit.

**How a call is counted:**
1. Before each attempt (also a repair or a fallback), its most is **reserved**: the estimated input plus the task's whole output limit. If that does not fit the project's budget or the tenant's ceiling, nothing is sent: `MODEL_BUDGET_EXCEEDED` (429) names the limit and what is left, with `Retry-After` until the next month. It does not fall back to another model, and it is audited.
2. An attempt that was not sent (model full or down, key unavailable) gives its reservation back as soon as it ends, so a fallback can use it. When the run ends, the others are **settled** with the ledger, in one transaction: a sent one costs the input and output the provider reported; one without both counts costs its whole reservation.
3. An attempt that is never settled, because its process died, **stays reserved**. Reserved counts like used and is never given back.

**Changing a limit** waits for reservations in progress, and every reservation after it sees the new limit. A lower limit does not cancel what is already reserved or used.

A replay with the same `Idempotency-Key` spends nothing.

**Usage:** `GET /v1/projects/{id}/models/usage?month=2026-12` (project members): used, reserved and the limit for the project and the tenant, and per task and model the attempts, reported tokens, charged tokens, attempts charged their reservation (`unreported`) and an estimated cost. `GET /v1/tenant/model-usage?month=` (tenant admins and auditors): the same per project, with its lines. Months from 2000 to 2099.

**Prices** are optional, per model in `INPROOM_MODELS`: `"price": {"input_per_mtok": 3.0, "output_per_mtok": 15.0, "currency": "USD"}`. They give an **estimate** from reported tokens with today's prices; attempts charged their reservation are not priced.

## Evaluation and the gate (INPROOM-257)

A **golden set** per task (`apps/api/evals/<task>/golden.json`) gives questions, the evidence a retrieval would give, and what a good answer does: its status, words it must have or must not have, and what it must cite. Some cases are **safety** cases (insufficient evidence, injected instructions, a redacted secret): they must pass whatever the score.

- **CI** plays the golden set on fake models: scoring, malformed JSON and its repair, invalid citations, a model that follows injected instructions.
- **`make eval-models`** plays it on the real models in `INPROOM_MODELS` (`MODEL=name` for one). **It costs money on a paid API** (about 8 calls per model and task, plus repairs), or use a local model. It writes `apps/api/evals/reports/<task>/<prompt>/<adapter>__<model>.json`. **Commit the reports.**
- A report **passes** when the score reaches the golden set's threshold (0.85) and no safety case failed. It counts only for the prompt and the golden set it was made with.
- **The gate:**
  - a route may only name a model with a passing report;
  - CI's "Evaluation gate" step fails when a task's prompt is neither the baseline in `apps/api/evals/prompts.lock.json` nor covered by a passing report.
- **The baseline was initially unevaluated.** The current `knowledge.answer@1` prompt now has a passing local-model report for `qwen3-4b-q4_k_m-think256` (8/8 cases, all safety cases passed). Other models still need their own passing report before a route may name them. Runtime settings and reproduction details: [local evaluation](../qa/MODEL-EVALUATION-2026-12-02.txt).

## Time, fallback and retries

- One deadline covers all attempts (60 s for `knowledge.answer@1`). A first model gets at most 60% of it when a fallback remains.
- The next allowed model is tried **only** when a model is unavailable, overloaded or timed out. Never after a refusal, rejection, bad credential, rate limit or truncation.
- The gateway does not retry the same model, except for the one repair.
- A retry with the same `Idempotency-Key`, input and person within 24 hours returns the stored answer. A failed run stores nothing, so the key can be used again.

## Errors

| Code | HTTP | What to do |
|---|---|---|
| `MODEL_NOT_CONFIGURED` | 503 | Check `INPROOM_MODELS`; the detail names the field |
| `MODEL_POLICY_DENIED` | 403 | The project's policy allows no configured model. Audited |
| `MODEL_UNSUPPORTED_CAPABILITY` | 422 | No allowed model has typed output or a large enough output limit |
| `MODEL_CONTEXT_TOO_LARGE` | 422 | Narrow `kinds`, or configure a model with a larger context |
| `MODEL_REFUSED` | 422 | The provider declined; rephrase |
| `MODEL_OUTPUT_TRUNCATED` | 502 | The output limit was reached. Reasoning counts towards it |
| `MODEL_OUTPUT_INVALID` | 502 | Invalid after one repair. If frequent, the model is too weak for the task |
| `MODEL_REQUEST_REJECTED` | 502 | Wrong model name, spending limit or billing, redirect or oversized reply |
| `MODEL_CREDENTIAL_INVALID` | 503 | Replace the key and restart |
| `MODEL_RATE_LIMITED`, `MODEL_OVERLOADED`, `MODEL_UNAVAILABLE` | 503 | Retry after `Retry-After` |
| `MODEL_BUSY` | 503 | Every model the project may use is at `max_concurrent`. Retry after `Retry-After`, or raise the limit |
| `MODEL_TIMEOUT` | 504 | Retry; if frequent, use a faster model |
| `MODEL_KEY_UNAVAILABLE` | 503 | The project's own key is revoked or not granted for this model ([secrets.md](secrets.md)). Never falls back |
| `SECRET_STORE_UNAVAILABLE` | 503 | The KMS cannot be used now. Retry; never falls back |
| `SECRET_INTEGRITY` | 500 | The project's key does not decrypt. Store it again |
| `MODEL_EVIDENCE_CHANGED` | 409 | Ask again with a new key |
| `IDEMPOTENCY_IN_PROGRESS` | 409 | Still running. After a crash the key is free again in 2 minutes |
| `MODEL_BUDGET_EXCEEDED` | 429 | The project's budget or the tenant's ceiling would be passed; the detail says which. Raise it, or wait for `Retry-After` (next month). Audited |
| `MODEL_LEDGER_UNAVAILABLE` | 503 | The attempt could not be recorded, so it was not sent. Retry shortly |

## What is kept

- `model_attempts`: one row per attempt, written before it is sent, with its reservation and versions. Append-only.
- `model_calls`: one row per attempt, append-only, with the versions and the charged tokens. Task, model, outcome, token counts (null = not reported), latency, SHA-256 of the input and output, citations, actor, trace id. **No prompt or answer text.** All attempts of a run carry the hash of the original input, so a repair has the same one. Citations to items no longer visible are withheld when the ledger is read.
- The `Idempotency-Key` store keeps the response, **including the answer**, for 24 hours.
- A hash hides text but does not stop someone with database access from testing a guess.
- Provider-side retention is between you and the provider.

## Telemetry

One log line per run, without text: `model task project=… {"call_id", "task", "outcome", "attempts": ["main:MODEL_OVERLOADED", "onsite:SUCCEEDED"], "keys": [null, null], "input_tokens", "output_tokens", "ms", "prompt", "route"}` (`prompt`: the first 12 characters of the prompt hash). Find a run by the `call_id` of the response, or by `trace_id` in the ledger.

## Check against real providers

`make check-models` runs three cases per configured model, with synthetic text. **It costs money and is never part of CI.** CI uses fake servers written from the providers' documentation, so behaviour against a real provider is unproven until someone runs this.

## Known limits

- Without a budget or a ceiling, anyone with `artifact.propose` can spend without limit.
- The input estimate is about twice the real size, so a call near a limit can be refused although it would fit.
- Embedding tokens are not counted against budgets.
- A retry after a crash calls the model again; the lost attempt stays reserved.
- The golden sets are small (8 cases for `knowledge.answer@1`). A passing report shows the model handles them, not every question.
- A run occupies one API worker thread for up to the deadline.
- Size is estimated at two bytes per token, about twice the real count for English: a request near the limit may be refused although it fits.
- The secret scrubber recognizes known shapes. Any other sensitive text in visible content is sent.
- Retrieved text is treated as data, but it can still bias an answer's wording.
