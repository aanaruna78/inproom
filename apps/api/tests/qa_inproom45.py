"""Independent evidence integrity and redaction acceptance checks; local fixtures only."""

import json

import pytest
from sqlalchemy import text

from app.evidence import redact
from tests import test_confluence_sources_integration as conf
from tests.test_audit_evidence_api_integration import fake, lines, span, written  # noqa: F401
from tests.tool_helpers import approved, write

env, selected = conf.env, conf.selected
pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "column,replacement",
    [
        ("result", {"id": "DIFFERENT", "version": 999}),
        ("error", {"code": "DIFFERENT", "message": "not the recorded error"}),
    ],
)
def test_integrity_checks_effect_receipt_and_error(selected, fake, owner_engine, column, replacement):  # noqa: F811
    x = selected
    if column == "error":
        fake.modes = ["refuse"]
    response = write(x, "confluence.write", approved(x, {"source_id": x.sid, "page_id": "101"}))
    assert response.status_code == (409 if column == "error" else 200), response.text
    x.chain = x.q("SELECT key FROM process_effects WHERE tenant_id=:t AND tool IS NOT NULL")
    with owner_engine.begin() as conn:
        conn.execute(
            text(
                f"UPDATE process_effects SET {column}=CAST(:v AS jsonb) "
                "WHERE tenant_id=:t AND tool IS NOT NULL"
            ),
            {"v": json.dumps(replacement), "t": x.tenant},
        )
    detail = x.client.get(f"/v1/projects/{x.pid}/evidence/{x.chain}", headers=x.h())
    assert detail.status_code == 200, detail.text
    exported = x.client.get(f"/v1/projects/{x.pid}/evidence/export", params=span(), headers=x.h())
    assert exported.status_code == 200, exported.text
    evidence = lines(exported)[1:-1]
    assert (
        not detail.json()["integrity"]["ok"] and not evidence[0]["integrity"]["ok"]
    ), f"Effect {column} differs; integrity={detail.json()['integrity']}"


def test_redaction_marker_is_stable_across_effect_and_evidence(selected, fake, monkeypatch):  # noqa: F811
    x = selected
    secret = "synthetic-only-secret-for-qa"
    monkeypatch.setattr(fake, "before", lambda *a: {"token": secret})
    monkeypatch.setattr(fake, "send", lambda *a: {"id": "W-QA", "token": secret})
    ref = approved(x, {"source_id": x.sid, "page_id": "101"})
    response = write(x, "confluence.write", ref)
    assert response.status_code == 200, response.text
    key = x.q("SELECT key FROM process_effects WHERE tenant_id=:t AND tool IS NOT NULL")
    detail = x.client.get(f"/v1/projects/{x.pid}/evidence/{key}", headers=x.h()).json()
    sent = next(r for r in detail["records"] if r["kind"] == "sent")["payload"]
    result = next(r for r in detail["records"] if r["kind"] == "result")["payload"]
    expected = redact.marker(secret)
    assert response.json()["result"]["token"] == expected
    assert (
        sent["before"]["token"] == expected and result["after"]["token"] == expected
    ), f"Expected one stable marker {expected}, before={sent['before']}, after={result['after']}"


def test_missing_whole_recent_chain_is_reported_as_an_integrity_gap(written, owner_engine):  # noqa: F811
    x = written
    with owner_engine.begin() as conn:
        conn.execute(
            text("DELETE FROM evidence_records WHERE tenant_id=:t AND chain=:c"),
            {"t": x.tenant, "c": x.chain},
        )
    assert x.q("SELECT count(*) FROM process_effects WHERE tenant_id=:t AND key=:c", c=x.chain) == 1
    response = x.client.get(f"/v1/projects/{x.pid}/evidence/{x.chain}", headers=x.h())
    listing = x.client.get(f"/v1/projects/{x.pid}/evidence", headers=x.h())
    exported = x.client.get(f"/v1/projects/{x.pid}/evidence/export", params=span(), headers=x.h())
    assert response.status_code == 200 and not response.json()["integrity"]["ok"], (
        f"Recent effect has no evidence, but detail={response.status_code} {response.text}; "
        f"list={listing.text}; export={exported.text}"
    )
