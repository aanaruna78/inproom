# Tool broker (INPROOM-44)

A process stage lists the tools it may use (`tools:` in its definition, see [process-definitions.md](process-definitions.md)). Every tool call goes through the broker (`app/tools/broker.py`). The broker checks the call immediately before it runs, keeps it inside the project's data, and, for writes, applies exactly a proposal that was approved (see [process-approvals.md](process-approvals.md)) at most once on its own.

## Tools

The registry (`app/tools/registry.py`) declares each tool with its kind, the permission it needs, its scope and its input schema. `GET …/process-instances/{iid}/tools` lists the current stage's tools, each with `available`.

| Tool | Kind | Permission | Scope | Today |
|---|---|---|---|---|
| `knowledge.search`, `knowledge.retrieve` | read | `project.read` | the project's knowledge | live |
| `jira.read` | read | `project.read` | the project's selected, active Jira projects | live |
| `confluence.read` | read | `project.read` | the project's selected, active Confluence spaces | live |
| `git.read` | read | `project.read` | the project's active repositories | live |
| `ci.read` | read | `project.read` | CI | no adapter: 503 `TOOL_UNAVAILABLE` |
| `jira.write`, `confluence.write`, `git.pr.comment`, `test.run` | write | `process.execute` | as their target | no provider adapter yet: 503 `TOOL_UNAVAILABLE` after every gate |

## Calling a tool

`POST …/process-instances/{iid}/tools/{tool}` with `{expected_entry, input}` (reads) or `{expected_entry, proposal: {entry, version, sha256}}` (writes), and an `Idempotency-Key`. A replay of the same key returns the first answer and runs nothing.

**Checks, in order.** Nothing is called, and no credential is opened, before all of them pass:
1. the project is visible to the caller (404 otherwise), the entry is the current one (409 `PROCESS_STATE_CHANGED`), and the instance is active (409 `PROCESS_NOT_ACTIVE`);
2. the tool exists (404 `TOOL_UNKNOWN`) and is on the current stage's `tools` (403 `TOOL_NOT_ON_STAGE`);
3. a read-only caller (for example `auditor`) never runs a tool, whatever their project roles (403 `PROCESS_ACTOR_NOT_ALLOWED`);
4. a person must be able to work on the stage; an agent step calls only on its own agent stage, as the person who started the instance, with their memberships read again now (403 `PROCESS_ACTOR_NOT_ALLOWED`). An agent's write goes through `broker.for_agent(…, proposal=…)` and the same gates and ledger as a person's; without a proposal it gets 409 `PROPOSAL_REQUIRED` (INPROOM-296);
5. the tool's permission (403 `FORBIDDEN`);
6. reads: the input matches the schema, with no NUL character and only finite numbers (422 `TOOL_INPUT_INVALID`), and stays inside the tool's scope (403 `TOOL_SCOPE_DENIED`). Writes take no input (422): they apply a proposal.

Every refusal of these checks, and of the write gates, is audited as `tool.call` (`DENIED`): the tool, the code and the reason, never the input (INPROOM-298).

**Read failures** are mapped to codes that each carry `retryable`: `TOOL_CREDENTIAL_INVALID`, `TOOL_NOT_FOUND_OR_NO_ACCESS`, `TOOL_RATE_LIMITED` (with `retry_after`), `TOOL_PROVIDER_UNAVAILABLE` and 504 `TOOL_TIMEOUT`. The instance stays usable.

## Writes

### The gates

They run under the instance lock, immediately before sending:

| Refusal | When |
|---|---|
| 409 `WRITES_DISABLED` (with `write_mode`) | The project's `write_mode` is not `approved_writes`. With `draft_only` the approved proposal is the draft |
| 409 `PROPOSAL_REQUIRED` | No proposal is named, or none exists at that entry and version |
| 409 `PROPOSAL_CHANGED` (with `current_sha256`) | The hash is not the stored proposal's |
| 409 `APPROVAL_STALE` (with `reasons`) | The proposal is not approved and fresh now (`approvals.require`): superseded, a source changed, an approval expired, an approver lost the right |
| 409 `APPROVAL_SCOPE_NOT_REQUIRED` | The stage's approval scope is not in the project's `approvals.required_scopes` |
| 409 `APPROVAL_STALE` ("N of M approvals within…") | Fewer fresh approvals than the stricter of the stage's quorum and the project's `min_approvers`, within the project's `expiry_hours` |
| 422 `TOOL_TARGET_INVALID` | The proposal's target does not suit the tool. Submit a proposal with a valid target |
| 403 `TOOL_SCOPE_DENIED` | The target is outside the project's active sources (another project's source included); a Confluence page that is not current in the named source's space (another space's, unknown, deleted, restricted or excluded); a Jira issue whose key is not in the named source's Jira project (INPROOM-295). A target without a page or issue (create) needs only the source |
| 503 `TOOL_UNAVAILABLE` | The tool has no adapter |

The adapter receives the proposal's stored target and body, never anything from the call.

### The ledger

Each write is one row in `process_effects` (migration 0044 adds `proposal_id`, `tool`, `sent_at` and status `not_sent`), keyed `write:{proposal id}:{tool}`. The adapter receives that key as its idempotency key.

1. Under the lock, the write is recorded as `started`, and committed.
2. The adapter sends it, outside any transaction.
3. Under the lock again, the result is recorded.

| Ledger status | Meaning | The next call |
|---|---|---|
| `succeeded` | Written | Returns the stored result, `ledger: "reused"`; nothing is sent. The call must still name the proposal's exact hash (409 `PROPOSAL_CHANGED` otherwise, INPROOM-297) |
| `failed` | The provider refused it, or an admin settled it as failed | 409 `TOOL_WRITE_FAILED`, `ledger: "reused"`, with `provider_code` |
| `not_sent` | Nothing reached the provider | Sends it (502 `TOOL_PROVIDER_UNAVAILABLE`, `retryable: true`, was the answer) |
| `started`, younger than the adapter's `timeout_s` + 60 s | Being sent | 409 `TOOL_WRITE_IN_PROGRESS`, `retryable: true` |
| `started`, older | The sender stopped (for example, a crash) | Marks it `unknown` and holds the instance |
| `unknown` | A timeout, or any error after sending | The instance is held: 409 `PROCESS_NOT_ACTIVE` |

### Settling an unknown write

A write whose result is unknown holds the instance with `PROCESS_EFFECT_UNKNOWN`. Nothing resends it on its own. A project admin checks the target system, then calls `POST …/settle` with `{decision, reason}`:
- `send_again`: the write was not made. The instance resumes, and the next call sends it once more with the same idempotency key;
- `fail`: it was made, or must not be made. The write is recorded as failed (`SETTLED_AS_FAILED`) and is never sent.

Settling a tool write moves no stage.

### Items of a proposal (INPROOM-330, INPROOM-49)

A write can apply one item of an approved proposal (`part`: the item's `ref`), with its own ledger key `write:{proposal id}:{tool}:{ref}`, evidence chain and receipt. A parent named by `ref` is resolved to the key its succeeded write returned. A later attempt of an item whose write failed for good is a new write (`…:{ref}~2`). Internally, a write can also be settled as succeeded with a checked result (`runtime.settle(…, "succeeded")`). Publishing the breakdown uses all of this: see [publishing to Jira](breakdown-publish.md).

### Evidence

Every step of a write (proposal, approval, each send, each result, each settlement) is also appended to the write's hash-chained evidence chain, keyed by the same ledger key (INPROOM-45). How to read, export, verify and retain it is in [audit-evidence.md](audit-evidence.md).

## Writing an adapter

An adapter implements `WriteAdapter` (`app/tools/writes.py`): `timeout_s` and `send(call, tool, target, body, key)`. It is installed with `writes.install(tool, adapter)`.
- Return the provider's result (stored, and returned to replays).
- Raise `Refused(code, message)` when the provider refused the change: it is final.
- Raise `NotSent` only when nothing can have reached the provider (for example, the connection was refused).
- Anything else, a timeout included, is treated as unknown.
- Pass `key` to the provider as its idempotency key where it supports one, so a `send_again` does not duplicate the write.

## Telemetry

- **Audit:**
  - `tool.call`: `DENIED` with the reason; `SUCCESS` for reads, with tool, scope, stage and entry; `FAILED` with the code. Payloads and results are never audited.
  - `tool.write`, with the proposal (entry, version, SHA-256) and the outcome, also written to the outbox in the same transaction.
  - The gates' approval denials also appear as `approval.require`.
- **Logs** (`inproom.tools`): `tool call`, `tool call failed`, `tool write` (tool, key, outcome), and the warning `tool write result unknown`.

## Common situations

- **"Why can't the agent read this source?"** The source must be selected in the project and active. The agent acts as its starter: if they left the project, or are read-only, it calls nothing.
- **A write answers `APPROVAL_STALE` after the stage moved on.** The approval went stale before the write: an approver left, a source changed, or the project's expiry passed. Send the stage back, submit again and approve again.
- **A write is held.** Check the target system for the change, using the ledger key in the logs, then settle with `send_again` or `fail`.
- **`TOOL_WRITE_IN_PROGRESS` stays.** The sender is still within its timeout. After it plus 60 s, the next call holds the instance for settling.

## Deploy and roll back

- **Deploy:** `make migrate` (0044), then restart the API. No data is rewritten.
- **Downgrade:** 0044 turns `not_sent` writes into `failed`, then drops `proposal_id`, `tool` and `sent_at`.

## Tests

- `tests/test_tool_registry_unit.py`: the registry and the catalogue.
- `tests/test_tool_broker_integration.py`: the checks and the read tools.
- `tests/test_tool_writes_integration.py`: the write gates and the ledger.
- `tests/test_tool_writes_resilience_integration.py`: crashes, timeouts, retries, replays and two calls at once.
- `tests/security/test_tool_broker_security.py`: bypass attempts and privilege changes. The role matrix and tenant-isolation suites cover both routes.
- The contract is `packages/contracts/openapi.json`; the web types are `apps/web/lib/api-schema.d.ts`.
