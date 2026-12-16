"""INPROOM-330 (story INPROOM-49): the broker applies ONE item of an approved proposal per write, through the
real Jira write adapter, against the fake Jira: once each, parents first with their real keys, an unknown
result looked up by the write key it was created with, a rate limit not sent, and a human edit never
overwritten."""

import pytest

from tests import test_jira_sources_integration as js
from tests.tool_helpers import approved, write

pytestmark = pytest.mark.integration
env = js.env
selected = js.selected


def adf(text):
    return {
        "type": "doc",
        "version": 1,
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}],
    }


def create(ref, type_id, summary, parent=None):
    fields = {
        "project": {"key": "ABC"},
        "issuetype": {"id": type_id},
        "summary": summary,
        "description": adf(summary),
    }
    if parent:
        fields["parent"] = {"ref": parent}
    return {
        "ref": ref,
        "kind": "story",
        "action": "create",
        "title": summary,
        "source_refs": [],
        "fields": fields,
    }


TREE = [
    create("E1", "10000", "Billing portal"),
    create("S1", "10001", "Pay an invoice", "E1"),
    create("T1", "10003", "Card form", "S1"),
]


def publish_ready(x, items=TREE):
    return approved(x, {"source_id": x.sid}, {"items": items, "counts": {}})


def part(x, ref, p, **kw):
    return write(x, "jira.write", ref | {"part": p}, **kw)


def effect(x, p):
    return x.q("SELECT status FROM process_effects WHERE tenant_id=:t AND key LIKE :k", k=f"%:jira.write:{p}")


def test_each_item_is_created_once_parents_first_with_their_real_keys(selected):
    x = selected
    ref = publish_ready(x)
    early = part(x, ref, "T1")
    assert (early.status_code, early.json()["code"]) == (409, "PARENT_NOT_PUBLISHED")
    keys = {}
    for p in ("E1", "S1", "T1"):
        r = part(x, ref, p)
        assert r.status_code == 200, r.text
        assert (r.json()["part"], r.json()["ledger"], r.json()["result"]["action"]) == (p, "sent", "create")
        keys[p] = r.json()["result"]["key"]
    assert keys == {"E1": "ABC-6", "S1": "ABC-7", "T1": "ABC-8"}
    assert x.jira.find("ABC-7")[1]["fields"]["parent"] == {"key": "ABC-6"}
    assert x.jira.find("ABC-8")[1]["fields"]["parent"] == {"key": "ABC-7"}
    again = part(x, ref, "E1")  # a retry, or a duplicate request: the ledger answers, nothing is sent
    assert (again.json()["ledger"], again.json()["result"]["key"]) == ("reused", "ABC-6")
    assert [w["key"] for w in x.jira.created()] == ["ABC-6", "ABC-7", "ABC-8"]
    pid = x.q("SELECT id FROM process_proposals WHERE tenant_id=:t")
    prop = x.jira.find("ABC-6")[1]["properties"]["inproom.operation"]
    assert prop == {"key": f"write:{pid}:jira.write:E1", "ref": "E1"}
    assert x.q("SELECT count(*) FROM process_effects WHERE tenant_id=:t AND tool='jira.write'") == 3
    link = again.json()["result"]["link"]
    assert link == "https://acme.atlassian.net/browse/ABC-6"


def test_an_unknown_create_is_found_by_its_write_key_and_never_duplicated(selected):
    x = selected
    ref = publish_ready(x)
    x.jira.fault("POST", "/issue", "apply_then_timeout")
    r = part(x, ref, "E1")
    assert r.status_code == 200, r.text
    assert (r.json()["result"]["key"], r.json()["result"]["found_by_lookup"]) == ("ABC-6", True)
    assert len(x.jira.created()) == 1 and effect(x, "E1") == "succeeded"
    assert x.q("SELECT status FROM process_instances WHERE tenant_id=:t") == "active"
    assert part(x, ref, "E1").json()["ledger"] == "reused" and len(x.jira.created()) == 1


def test_an_unknown_create_that_is_not_in_jira_holds_the_instance(selected):
    x = selected
    ref = publish_ready(x)
    x.jira.fault("POST", "/issue", "timeout")  # lost before Jira applied it: the lookup finds nothing
    r = part(x, ref, "E1")
    assert (r.status_code, r.json()["code"]) == (409, "PROCESS_EFFECT_UNKNOWN")
    assert x.q("SELECT status FROM process_instances WHERE tenant_id=:t") == "held"
    assert effect(x, "E1") == "unknown" and x.jira.created() == []


def test_a_500_is_unknown_too_and_the_lookup_decides(selected):
    x = selected
    ref = publish_ready(x)
    x.jira.fault("POST", "/issue", "500")
    r = part(x, ref, "E1")
    assert (r.status_code, r.json()["code"]) == (409, "PROCESS_EFFECT_UNKNOWN")


def test_rate_limits_and_an_unreachable_jira_send_nothing_and_say_when_to_retry(selected):
    x = selected
    ref = publish_ready(x)
    x.jira.fault("POST", "/issue", "429", retry_after=42)
    limited = part(x, ref, "E1")
    assert (limited.status_code, limited.json()["code"], limited.json()["retry_after"]) == (
        502,
        "TOOL_PROVIDER_UNAVAILABLE",
        42,
    )
    x.jira.fault("POST", "/issue", "connect")
    assert part(x, ref, "E1").json()["code"] == "TOOL_PROVIDER_UNAVAILABLE"
    x.jira.fault("POST", "/issue", "503")
    assert part(x, ref, "E1").json()["code"] == "TOOL_PROVIDER_UNAVAILABLE"
    assert effect(x, "E1") == "not_sent" and x.jira.created() == []
    ok = part(x, ref, "E1")
    assert ok.status_code == 200 and ok.json()["result"]["key"] == "ABC-6"
    assert len(x.jira.created()) == 1


def test_a_refused_create_is_final_for_that_item_and_says_why(selected):
    x = selected
    ref = publish_ready(x)
    x.jira.fault("POST", "/issue", "400")
    r = part(x, ref, "E1")
    assert (r.status_code, r.json()["code"], r.json()["provider_code"]) == (
        409,
        "TOOL_WRITE_FAILED",
        "JIRA_FIELD_INVALID",
    )
    assert part(x, ref, "E1").json()["ledger"] == "reused"
    unknown = part(x, ref, "NOPE")
    assert (unknown.status_code, unknown.json()["code"]) == (422, "TOOL_PART_UNKNOWN")
    whole = write(x, "jira.write", ref)  # the whole proposal at once is not a Jira item
    assert (whole.json()["code"], whole.json()["provider_code"]) == (
        "TOOL_WRITE_FAILED",
        "JIRA_ITEM_REQUIRED",
    )


def update(ref, key, current, new, seen="2026-11-20T10:00:00.000+0000"):
    return {
        "ref": ref,
        "kind": "epic",
        "action": "update",
        "title": new,
        "source_refs": [],
        "key": key,
        "fields": {"summary": {"current": current, "new": new}},
        "seen_updated": seen,
    }


def test_updates_change_only_approved_fields_and_never_overwrite_a_human_edit(selected):
    x = selected
    items = [
        update("U1", "ABC-1", "Invoicing", "Invoicing and payments"),
        update("U2", "ABC-2", "Create invoice", "Create an invoice"),
        update("U3", "ABC-3", "Send invoice", "Send an invoice", seen="2026-11-22T09:00:00.000+0000"),
    ]
    ref = publish_ready(x, items)
    ok = part(x, ref, "U1")
    assert ok.status_code == 200 and ok.json()["result"]["fields"] == ["summary"]
    assert x.jira.find("ABC-1")[1]["fields"]["summary"] == "Invoicing and payments"
    assert x.jira.writes[-1] == {
        "method": "PUT",
        "key": "ABC-1",
        "fields": {"summary": "Invoicing and payments"},
    }
    x.jira.edit("ABC-2", summary="Create invoice (edited by Grace)")
    clash = part(x, ref, "U2")
    assert (clash.status_code, clash.json()["provider_code"]) == (409, "JIRA_CONFLICT")
    assert clash.json()["details"]["conflicts"]["summary"] == {
        "approved_current": "Create invoice",
        "live": "Create invoice (edited by Grace)",
        "new": "Create an invoice",
    }
    assert x.jira.find("ABC-2")[1]["fields"]["summary"] == "Create invoice (edited by Grace)"
    x.jira.edit("ABC-3", labels=["touched"])  # any edit after the approval's inventory time
    later = part(x, ref, "U3")
    assert later.json()["provider_code"] == "JIRA_CONFLICT"
    assert set(later.json()["details"]["conflicts"]) == {"updated"}
    assert [w["key"] for w in x.jira.writes] == ["ABC-1"]


def test_an_unknown_update_is_found_when_jira_holds_the_new_values(selected):
    x = selected
    ref = publish_ready(x, [update("U1", "ABC-1", "Invoicing", "Invoicing and payments")])
    x.jira.fault("PUT", "/issue/ABC-1", "apply_then_timeout")
    r = part(x, ref, "U1")
    assert r.status_code == 200 and r.json()["result"]["found_by_lookup"] is True


def reuse(ref, key):
    return {"ref": ref, "kind": "epic", "action": "reuse", "title": "x", "source_refs": [], "key": key}


def test_a_reused_issue_must_still_be_there_in_the_project(selected):
    x = selected
    ref = publish_ready(x, [reuse("R1", "ABC-1"), reuse("R2", "ABC-2"), reuse("R3", "ABC-3")])
    ok = part(x, ref, "R1")
    assert ok.status_code == 200 and ok.json()["result"] == {
        "action": "reuse",
        "key": "ABC-1",
        "id": "20001",
        "link": "https://acme.atlassian.net/browse/ABC-1",
    }
    x.jira.delete("ABC-2")
    assert part(x, ref, "R2").json()["provider_code"] == "ISSUE_NOT_FOUND"
    x.jira.move("ABC-3", "NOEP")
    assert part(x, ref, "R3").json()["provider_code"] == "ISSUE_MOVED"
    assert x.jira.writes == []
