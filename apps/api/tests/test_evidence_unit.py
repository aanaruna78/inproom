"""INPROOM-299 (story INPROOM-45 AC 2, 3): redaction, canonical hashing and chaining, and integrity rules."""

from datetime import UTC, datetime, timedelta

import pytest

from app.evidence import ledger, redact

SECRETS = [
    "Bearer abcdefghijklmnop.qrstuv",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----",
    "AKIAIOSFODNN7EXAMPLE",
    "ghp_" + "a" * 36,
    "github_pat_" + "b" * 40,
    "xoxb-1234567890-abcdef",
    "sk-proj-" + "c" * 30,
    "AIza" + "d" * 35,
    "ATATT" + "e" * 30,
]


@pytest.mark.parametrize("secret", SECRETS)
def test_credential_patterns_are_redacted_inside_text(secret):
    out = redact.scrub({"message": f"the provider said: {secret} (end)"})
    assert secret not in out["message"] and "[redacted:" in out["message"]
    assert out["message"].startswith("the provider said: ") and out["message"].endswith(" (end)")


def test_a_password_in_a_url_is_redacted_and_the_url_stays_readable():
    out = redact.scrub_text("cannot reach https://bot:hunter2@jira.example.com/rest")
    assert "hunter2" not in out and out.startswith("cannot reach https://bot:[redacted:")
    assert out.endswith("@jira.example.com/rest")


@pytest.mark.parametrize(
    "key",
    [
        "token",
        "access_token",
        "Password",
        "Authorization",
        "cookie",
        "api_key",
        "apiKey",
        "x-api-key",
        "private_key",
        "client_secret",
        "credentials",
        "session_id",
        "Signature",
    ],
)
def test_values_under_secret_keys_are_redacted_whatever_they_are(key):
    out = redact.scrub({"outer": [{key: {"nested": "plain words"}}]})
    value = out["outer"][0][key]
    assert isinstance(value, str) and value.startswith("[redacted:") and "plain words" not in value


def test_ordinary_text_and_hashes_are_left_alone():
    plain = {
        "author": "dev",
        "summary": "session notes about the token bucket",
        "sha256": "a" * 64,
        "id": "W-1",
        "version": 3,
        "tokens_used": 12,
        "url": "https://jira.example.com/browse/ABC-1",
    }
    assert redact.scrub(plain) == plain


def test_equal_secrets_get_equal_markers_and_values_become_storable():
    a, b = redact.scrub_text("Bearer abcdefghijklmnop"), redact.scrub_text("Bearer abcdefghijklmnop")
    assert a == b and a != redact.scrub_text("Bearer zyxwvutsrqponmlk")
    assert redact.scrub({"t": "a\x00b", "n": float("inf"), "x": None}) == {"t": "a�b", "n": "inf", "x": None}


def chain_of(*kinds, effect_status="succeeded"):
    rows, prev = [], ledger.GENESIS
    at = datetime(2026, 12, 13, tzinfo=UTC)
    for i, kind in enumerate(kinds, start=1):
        payload = {"outcome": effect_status} if kind == "result" else {"n": i}
        r = {
            "chain": "write:p:t",
            "seq": i,
            "kind": kind,
            "actor": {"kind": "system"},
            "payload": payload,
            "prev_sha256": prev,
            "recorded_at": at + timedelta(seconds=i),
        }
        r["sha256"] = ledger.row_hash(r)
        rows.append(r)
        prev = r["sha256"]
    sends = kinds.count("sent")
    return rows, {"status": effect_status, "sends": sends}


def test_a_whole_chain_is_intact():
    rows, effect = chain_of("proposal", "approval", "sent", "result")
    assert ledger.integrity(rows, effect) == {"ok": True, "problems": []}
    rows, effect = chain_of("proposal", "approval", "sent", "result", "settled", "sent", "result")
    assert ledger.integrity(rows, effect)["ok"]


def test_the_first_row_links_to_the_genesis_hash_and_every_hash_covers_its_time():
    rows, _ = chain_of("proposal")
    assert rows[0]["prev_sha256"] == "0" * 64
    moved = rows[0] | {"recorded_at": rows[0]["recorded_at"] + timedelta(microseconds=1)}
    assert ledger.row_hash(moved) != rows[0]["sha256"]


def problems(rows, effect):
    return ledger.integrity(rows, effect)["problems"]


def test_an_altered_row_is_reported():
    rows, effect = chain_of("proposal", "approval", "sent", "result")
    rows[1]["payload"] = {"n": 99}
    assert problems(rows, effect) == ["row 2: altered (its hash does not match its content)"]


def test_a_missing_or_extra_row_is_reported():
    rows, effect = chain_of("proposal", "approval", "sent", "result")
    found = problems([rows[0], rows[2], rows[3]], effect)
    assert any("expected sequence 2" in p for p in found) and any("broken link" in p for p in found)
    extra = dict(rows[3]) | {"seq": 5}  # a copy of the result, appended
    found = problems([*rows, extra], effect)
    assert "row 5: altered (its hash does not match its content)" in found
    assert "row 5: result cannot follow result" in found


def test_steps_out_of_order_are_reported():
    rows, effect = chain_of("proposal", "sent", "result")
    assert "row 2: sent cannot follow proposal" in problems(rows, effect)


def test_a_send_without_a_result_is_reported_unless_it_is_in_flight():
    rows, effect = chain_of("proposal", "approval", "sent", effect_status="started")
    assert problems(rows, effect) == []
    rows, effect = chain_of("proposal", "approval", "sent", effect_status="unknown")
    assert problems(rows, effect) == ["missing result: the last send has no result, and the write is unknown"]


def test_a_result_that_disagrees_with_the_effect_ledger_is_reported():
    rows, effect = chain_of("proposal", "approval", "sent", "result", effect_status="succeeded")
    found = problems(rows, effect | {"status": "failed"})
    assert found == ["mismatch: the last result is succeeded, the effect ledger says failed"]
    assert "mismatch: 1 sent rows, the effect ledger counts 2 sends" in problems(rows, effect | {"sends": 2})


def test_a_chain_without_its_write_or_a_write_without_its_chain_is_reported():
    rows, _ = chain_of("proposal", "approval")
    assert problems(rows, None) == ["no write in the effect ledger matches this chain"]
    assert problems([], {"status": "succeeded", "sends": 1}) == ["the write has no evidence"]


# ---------------------------------------------------------------- QA fixes (INPROOM-302, 304)


def with_last(rows, payload):
    """`rows` with the last row's payload replaced, and the chain rehashed."""
    rows, prev = [dict(r) for r in rows], ledger.GENESIS
    rows[-1]["payload"] = payload
    for r in rows:
        r["prev_sha256"] = prev
        r["sha256"] = prev = ledger.row_hash(r)
    return rows


def test_the_receipt_and_error_must_match_the_effect_ledger():
    rows, effect = chain_of("proposal", "approval", "sent", "result")
    rows = with_last(rows, {"outcome": "succeeded", "after": {"id": "W-1", "version": 1}})
    same = effect | {"result": {"id": "W-1", "version": 1}, "error": None}
    assert problems(rows, same) == []
    assert problems(rows, same | {"result": {"id": "OTHER", "version": 999}}) == [
        "mismatch: the last result's receipt differs from the effect ledger's result"
    ]
    assert problems(rows, same | {"error": {"code": "X"}}) == [
        "mismatch: the last result's error differs from the effect ledger's error"
    ]
    refused, effect = chain_of("proposal", "approval", "sent", "result", effect_status="failed")
    refused = with_last(
        refused, {"outcome": "failed", "error": {"code": "PROVIDER_REFUSED", "message": "no"}}
    )
    recorded = effect | {"result": None, "error": {"code": "PROVIDER_REFUSED", "message": "no"}}
    assert problems(refused, recorded) == []
    assert problems(refused, recorded | {"error": {"code": "DIFFERENT", "message": "no"}}) == [
        "mismatch: the last result's error differs from the effect ledger's error"
    ]
    assert problems(rows, effect | {"status": "succeeded"}) == []  # receipts not loaded: not compared


def test_a_settlement_must_match_the_effect_ledger():
    rows, effect = chain_of("proposal", "approval", "sent", "result", "settled", effect_status="unknown")
    again = with_last(rows, {"decision": "send_again", "reason": "checked"})
    assert problems(again, effect | {"status": "settled"}) == []
    assert problems(again, effect | {"status": "failed"}) == [
        "mismatch: settled as send_again, the effect ledger says failed"
    ]
    failed = with_last(rows, {"decision": "fail", "reason": "checked"})
    settled = {"status": "failed", "error": {"code": "SETTLED_AS_FAILED", "message": "checked"}}
    assert problems(failed, effect | settled) == []
    assert problems(failed, effect | settled | {"error": {"code": "PROVIDER_REFUSED"}}) == [
        "mismatch: settled as fail, but the effect ledger's error is not SETTLED_AS_FAILED"
    ]


SECRET = "synthetic-only-secret"


@pytest.mark.parametrize(
    "value",
    [
        {"token": SECRET},
        {"credentials": {"user": "u", "pass": SECRET}},
        {"nested": [{"api_key": SECRET}, "Bearer abcdefghijklmnop.qrstuv"]},
        "clone https://deploy:hunter2secret@git.example.com/repo.git failed",
        "ghp_" + "q" * 36 + " and eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N",
        {"message": "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBg\n-----END PRIVATE KEY-----"},
        {"bad\x00key": float("inf")},
    ],
)
def test_scrubbing_twice_changes_nothing(value):
    once = redact.scrub(value)
    assert redact.scrub(once) == once


def test_a_secret_keeps_its_own_marker_through_every_scrub():
    expected = redact.marker(SECRET)
    assert redact.scrub(redact.scrub({"token": SECRET})) == {"token": expected}
    url = redact.scrub(redact.scrub("https://u:" + SECRET + "@host/x"))
    assert url == f"https://u:{expected}@host/x"
    assert redact.scrub({"token": "[redacted:0123456789ab] and more"})["token"] != (
        "[redacted:0123456789ab] and more"
    )  # only a whole, well-formed marker is kept as it is
