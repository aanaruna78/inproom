# Secrets and customer model keys (INPROOM-38)

INPROOM stores two kinds of secrets: connector credentials (Git, Jira, Confluence, webhook signing) and customer model keys. Each has its own random data key (AES-256-GCM), and a KMS wraps that data key. Tenant, owner, purpose or version, and for model keys the destination are bound into the encryption: a ciphertext copied anywhere else does not decrypt.

## Choose a KMS

| Setting | Meaning |
|---|---|
| `INPROOM_KMS_PROVIDER` | `env` (default: wraps with `INPROOM_SECRETS_KEY`) or `vault-transit` (HashiCorp Vault, OpenBao) |
| `INPROOM_KMS_URL` | For example `https://vault.example.com` |
| `INPROOM_KMS_ALLOWED_HOSTS` | Where the KMS may be. Default: empty, so nothing is allowed |
| `INPROOM_KMS_KEY` | Name of the Transit key |
| `INPROOM_KMS_TOKEN_FILE` | File with the token, read on every use so that a Vault agent can renew it. Wins over `INPROOM_KMS_TOKEN` |
| `INPROOM_KMS_TIMEOUT_SECONDS` | Total time for one KMS call. Default 3 |

`INPROOM_SECRETS_KEY` stays **required** with Vault: it reads rows not moved yet, signs Jira page tokens and keys the hashes that identify model keys. Back it up.

Create the key and a policy that can do no more than INPROOM needs:

```sh
vault secrets enable transit
vault write transit/keys/inproom type=aes256-gcm96
vault policy write inproom - <<'POLICY'
path "transit/encrypt/inproom" { capabilities = ["update"] }
path "transit/decrypt/inproom" { capabilities = ["update"] }
path "transit/rewrap/inproom"  { capabilities = ["update"] }
POLICY
```

Keep deletion of the key disabled (Vault's default). **If the Transit key is lost, every secret it wrapped is lost.**

## Change the KMS or its key

1. Set the new configuration and restart the API and the worker. Older rows stay readable by the KMS that wrapped them, so keep that one reachable.
2. Run `make rewrap-secrets`. It prints counts (`moved`, `current`, `changed`, `unreadable`, `stopped`), never a value.
3. Run it until everything is `current`. Only then retire the old key.

| Change | Do |
|---|---|
| `env` to Vault | Set `INPROOM_KMS_*`, then the steps above |
| Transit rotation | `vault write -f transit/keys/inproom/rotate`, then `make rewrap-secrets`. Raise `min_decryption_version` only after it says `current` for everything |
| A different Transit key | Change `INPROOM_KMS_KEY`. Rows remember the key that wrapped them |
| `INPROOM_SECRETS_KEY` | Move the old one to `INPROOM_SECRETS_OLD_KEYS` (`id=base64`), set a new key and id, then `make rewrap-secrets` |

It is safe to run while INPROOM is up, to interrupt, and to repeat. A secret changed meanwhile wins. Exit codes: 0 everything current, 1 some rows are unreadable (their ids are printed), 2 the KMS is unavailable (run it again).

## Customer model keys

Tenant admins only (`tenant.model_key.manage`), by API. There is no screen yet (INPROOM-125).

| Step | Call |
|---|---|
| Store | `POST /v1/model-keys` with `name`, `adapter`, `base_url`, `key` and an `Idempotency-Key` |
| Grant | `PUT /v1/model-keys/{id}/grants/{project}` with `{"models": ["main"]}`: exactly these models |
| Rotate | `PUT /v1/model-keys/{id}/secret` with `If-Match: "<version>"` |
| Revoke | `POST /v1/model-keys/{id}/revoke` |
| Remove a grant | `DELETE /v1/model-keys/{id}/grants/{project}` |

- A key is **write-only**. `key_hash` identifies it and holds no part of it.
- It is checked with the provider's model list before it is stored, which costs nothing. `verified: false`: the provider would not say. A server that needs no key accepts any key.
- It belongs to one origin and is sent nowhere else, even if `INPROOM_MODELS` changes.

### Which key a call uses

Decided again before every attempt. `GET /v1/projects/{id}/models` shows it as `key`.

| Project | Model | `key` |
|---|---|---|
| No grants | Has a deployment key | `deployment` |
| No grants | Needs none | `none` |
| Any grant | Granted, key active and on the model's origin | `customer` |
| Any grant | Not granted, `local`, needs no key | `none` |
| Any grant | Anything else | `unavailable`: it cannot run |

A project with any grant **never** uses the deployment's key, not even as fallback.

- **Revoking** keeps the grants, so calls fail. That is what to do when a key has leaked. Also revoke it at the provider: INPROOM cannot.
- **Removing the last grant** returns the project to the deployment's key. The audit event says so.
- **Replacing a revoked key:** store the new one and grant it. The revoked key's models are taken over in one step. Do not remove the old grant first. To take over from a key that is still active, send `"replace": true`.

### The embedder (INPROOM-249)

The same rule covers the deployment's embedder, under the name `INPROOM_EMBEDDING_MODEL`: grant a key for that name to embed a project's documents and queries on the customer's account. A project with other grants only may use a built-in or on-site embedder, but not a cloud one. See [vector-index.md](vector-index.md#customer-keys-inproom-249).

## Errors

| Code | HTTP | What to do |
|---|---|---|
| `SECRET_STORE_UNAVAILABLE` | 503 | The KMS is unreachable, sealed, refusing the token or misconfigured. The log line `secret store unavailable` says which. Service resumes by itself; sync jobs wait without using up attempts |
| `SECRET_INTEGRITY` | 500 | A stored secret does not decrypt. Audited as `secret.open`. Store it again, or check the keys |
| `MODEL_KEY_UNAVAILABLE` | 503 | The project's key is revoked, not granted for an allowed model, or changed during the call. Nothing was sent. Audited |
| `MODEL_CREDENTIAL_INVALID` | 503 | The provider rejected the key. `last_rejected_at` is set. Rotate it |
| `MODEL_KEY_REJECTED` | 422 | The provider rejected the key on store or rotate. Nothing was stored |
| `MODEL_KEY_UNVERIFIABLE` | 503 | The provider could not be asked. Nothing was stored; retry |
| `MODEL_KEY_REVOKED` | 409 | Store a new key |
| `MODEL_KEY_NAME_EXISTS` | 409 | Choose another name. A revoked key keeps its name |
| `MODEL_KEY_GRANT_EXISTS` | 409 | The project uses another active key for this model; send `replace` |
| `MODEL_KEY_ORIGIN_NOT_ALLOWED` | 422 | The base URL is not on a model egress allowlist |
| `MODEL_KEY_ORIGIN_MISMATCH` | 422 | The model has another address or adapter than the key |
| `MODEL_UNKNOWN` | 422 | No such model in `INPROOM_MODELS` |

Revoking works while the KMS is down. Everything else that needs a secret fails until it returns: nothing is kept unwrapped.

## Telemetry

The log line `model task` has `keys`: the key id and version of each attempt, or null. The ledger has `key_id` and `key_version`. `last_used_at` and `last_rejected_at` are on the key. Changes are audited as `model_key.created`, `.rotated`, `.revoked`, `.granted` and `.grant_removed`.

## Deploy and roll back

- **Do not run the release before INPROOM-38 beside this one.** It cannot read secrets this one writes.
- Migration 0029 refuses to downgrade while such secrets exist, because they could never be read again.
- Backups of the database are useless without the KMS key and `INPROOM_SECRETS_KEY`, and keep destroyed ciphertext until they expire.

## Known limits

- **Vectors are shared within the tenant** (INPROOM-249): text already embedded for another project is not sent again, so a customer key covers what its project sends, not every vector it reads.
- Whoever operates the deployment controls the KMS token. This protects stored data, backups and logs, not against the operator.
- Python cannot reliably erase a key from memory. A request already sent cannot be recalled.
- A stored answer is replayed for 24 hours to the person who asked, also after the key was revoked. No model is called.
- Redaction finds the exact key in use, plain or JSON-escaped, in what is sent and in what comes back. It does not find another encoding, a key split across two pieces of evidence, or another project's key of unknown shape.
- A webhook delivery causes a KMS call before its signature can be checked, because the signing secret is encrypted too.
- Connector secrets are read inside a database transaction, so the KMS call (3 s at most) happens there.
- The Transit mount is `transit`; Vault Enterprise namespaces are not supported. The client is tested against a fake: **behaviour against a real Vault or OpenBao is unproven.**
