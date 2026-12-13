# Approvals (INPROOM-43)

An approval stage of a process (see [process-definitions.md](process-definitions.md) and [process-instances.md](process-instances.md)) decides on a **proposal**. A proposal is an immutable version of what is being approved. An approval applies to exactly one version, as the approver saw it, and counts only while it is **fresh**. If the proposal or its sources change, or the approval gets too old, a fresh approval is needed.

## Tables (migrations 0041 to 0043)

| Table | What it holds | Application role may |
|---|---|---|
| `process_proposals` | One row per version of a stage entry: summary, body (JSON), target, the pinned sources (object and revision), the SHA-256, the proposer, and the definition version it was submitted under (`process_version`, 0043) | insert, read |
| `process_votes` | Gains the proposal it approves, that proposal's SHA-256, the voter's tenant roles at the vote, and an expiry | insert, read |

Both have forced row-level security by tenant. Neither can be changed or deleted by the application role, so a version, once written, stays as it was approved.

## Submitting a proposal

`POST …/process-instances/{iid}/proposals` with `{summary, body, target, sources, expected_entry}` and an `Idempotency-Key`.

- **Who:** the stage's proposer (the person who ended the previous stage) or a project admin. Anyone else gets 403 `PROPOSAL_NOT_ALLOWED`, audited as `process.propose`.
- **Where:** only to an approval stage, at the current entry. Anything else gets 409 `PROCESS_OUTCOME_INVALID` or `PROCESS_STATE_CHANGED`.
- **Limits:** the body is at most 256 KB as JSON, with up to 100 sources. Each source must be visible to the project, and it is pinned to its current revision. No string or key may contain the NUL character, and every number must be finite (PostgreSQL stores neither). Breaking a limit gives 422 `PROPOSAL_INVALID`, with the path (for example `body.draft.text[1]`), and nothing is stored.
- **The hash:** SHA-256 over canonical JSON of summary, body, target and the pinned sources (keys sorted, sources ordered by object id). Body and target are hashed **as PostgreSQL stores them**: JSONB rewrites some numbers (`1e20` is returned as `100000000000000000000`), and the API returns the stored form. A stored row therefore always hashes to its record, and only a real change to the row makes it stale (INPROOM-288).
- **Versions:** the same content as the latest version is a replay (200, the same version). New content, or the same content after a source changed, is the next version (201). Concurrent submissions get consecutive versions.

`GET …/proposals` lists the current entry's versions, oldest first. `GET …/proposals/{version}` returns one version. Both take `?entry=N` to read an earlier stage entry: once an approval moves the stage on, or a rejection sends it back, its proposals stay readable there (INPROOM-289). Each entry numbers its versions from 1, so entry and version together name one proposal. The journal's `approved` and `rejected` moves record the version, and each move's `entry` is the one it starts, so the approval stage's entry is the move's entry minus one. Each comes with its `approval`, computed now:
- `status`: one of `pending`, `approved`, `stale`, `superseded` or `rejected`;
- `reasons`;
- `approvals`: the fresh approvers;
- `needed`;
- `votes`: every vote, with `fresh` and its own reasons.

## Voting

`POST …/votes` with `{decision, expected_entry, proposal_version, proposal_sha256, comment}`. The version and hash are what the approver reviewed.

| Refusal | When |
|---|---|
| 409 `PROPOSAL_REQUIRED` | The stage has no proposal yet |
| 409 `PROPOSAL_CHANGED` (with `current_version`, `current_sha256`) | The vote names an older version, or a hash other than the latest version's. Review the current one and vote on it |
| 409 `PROPOSAL_STALE` (with `reasons`) | The latest version is already stale: a source changed or is withheld. The proposer resubmits |
| 403 `FORBIDDEN` | The caller cannot decide this stage's scope, or is read-only (for example `auditor`) |
| 403 `SELF_APPROVAL_FORBIDDEN` | The caller ended the previous stage or submitted this version |
| 409 `PROCESS_VOTE_DUPLICATE` | The caller already rejected this version, or their approval of it is still fresh |

The 403 refusals are audited as `approval.decide`. A rejection moves the stage on `rejected` at once. When enough fresh approvals are counted, the stage moves on `approved`. The journal's move records the proposal version, its hash and the approvers.

## Freshness

**Whose policy:** a proposal is always judged by the approval policy (quorum, scope, expiry) of the definition version it was submitted under, `process_version`, never the instance's current one. Definitions are immutable, so that policy never changes. A migration starts a new stage entry. It never approves, or un-approves, an earlier entry's proposal: a one-of-two proposal stays `pending` after a migration to a one-approver version, and `require` refuses it. The new entry needs its own proposal and its own approvals (INPROOM-291).

An approval counts only while all of these hold:
1. its version is the latest of its stage entry, and the stored row still hashes to its SHA-256;
2. every pinned source is still at its pinned revision, and still visible to the project;
3. it has not expired. A stage sets `approval: {expires_seconds: …}` (60 seconds to 90 days); the default is 7 days;
4. the approver may still decide the stage's scope (their tenant roles at the vote, and their project membership now), and is not a proposer.

Freshness is computed when it is needed, from the stored rows. Nothing is rewritten. A stale approval stays in the history with its reasons. Someone whose approval expired, or who lost and regained the right, may approve the same version again.

**Before use:** `approvals.require` checks freshness again immediately before anything acts on an approval. That is the stage's move on `approved`, and every tool write, which also applies the project's approval settings (see [tool-broker.md](tool-broker.md)). If the approval is no longer fresh, it raises 409 `APPROVAL_STALE` with `approval_status` and `reasons`, and audits a denial as `approval.require`.

## Telemetry

- **Audit:**
  - `process.proposed` (version, SHA-256, number of sources);
  - `process.voted` (decision, proposal version and SHA-256);
  - `process.advanced`.

  Denials are audited as `process.propose`, `approval.decide` and `approval.require`.
- **Outbox:** every audited change above is also written to the outbox, in the same transaction.
- **Evidence:** when an approved proposal is written through a tool, its proposal, approvers, votes and quorum are recorded in the write's evidence chain (INPROOM-45): see [audit-evidence.md](audit-evidence.md).

## Common situations

- **"Why is my approval not counted?"** Read `GET …/proposals/{version}`: each vote has `fresh` and its reasons.
- **"What exactly was approved?"** After the stage moves on, read `GET …/proposals/{version}?entry=N` with the approval stage's entry. It returns the content, the pinned sources, the votes and whether the approval would still be fresh now.
- **A source document changed during review.** The version is `stale`. The proposer submits again; the same content then pins the new revision as the next version, and approvers vote on it.
- **An approver left the project.** Their approvals stop counting. Another approver of the scope votes.
- **Approvals are slow and expire.** Set `approval.expires_seconds` on the stage in a new definition version, and migrate (see [process-definitions.md](process-definitions.md)).

## Deploy and roll back

- **Deploy:** `make migrate` (0041 to 0043), then restart the API. 0043 backfills `process_version` from the journal: the version in force at a proposal's entry is the `from_version` of the first migration after that entry, or else the instance's current version. It lifts forced row security on `process_proposals`, `process_steps` and `process_instances` only for that update, and restores it in the same transaction. No other data is rewritten.
  - Votes cast before this release name no proposal, and never count.
  - An instance waiting at an approval stage needs its proposer to submit a proposal; then approvers vote again.
- **Downgrade:** 0043 drops `process_version`. 0042 deletes the votes bound to proposals and restores the one-vote-per-entry constraint. 0041 then drops all proposals.

## Tests

- `tests/test_process_proposals_unit.py` and `tests/test_process_proposals_integration.py`: hashing, versions and submission.
- `tests/test_process_approvals_integration.py`: binding and freshness.
- `tests/test_process_approval_races_integration.py`: races and replays.
- `tests/security/test_process_approval_security.py`: scope, read-only callers and other projects. The role matrix and tenant-isolation suites cover the routes.
- `tests/test_process_resilience_integration.py`: SDLC and STLC end to end, with a proposal at every approval stage.
