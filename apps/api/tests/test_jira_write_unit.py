"""INPROOM-330 (story INPROOM-49): the Jira write adapter's pure parts: comparable values, conflicts, keys."""

import httpx

from app.tools import broker
from app.tools.jira_write import _retry_after, conflicts, text_of


def adf(*texts):
    return {
        "type": "doc",
        "version": 1,
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": t}]} for t in texts],
    }


def test_values_compare_by_what_a_person_sees():
    assert text_of(adf("Pay  the", "invoice")) == "Pay the invoice"
    assert text_of({"id": "10001", "name": "Story"}) == "10001"
    assert text_of({"accountId": "acc-1"}) == "acc-1"
    assert text_of(["a ", {"value": "b"}]) == ["a", "b"]
    assert text_of("  Send   invoice ") == "Send invoice" and text_of(5) == 5


def test_a_conflict_is_a_field_or_an_update_after_what_the_approval_saw():
    item = {
        "fields": {
            "summary": {"current": "Invoicing", "new": "Invoicing v2"},
            "description": {"current": None, "new": adf("New")},  # the inventory does not hold it
        },
        "seen_updated": "2026-11-20T10:00:00.000+0000",
    }
    same = {
        "fields": {
            "summary": "Invoicing",
            "description": adf("Old"),
            "updated": "2026-11-20T10:00:00.000+0000",
        }
    }
    assert conflicts(item, same) == {}
    edited = {"fields": same["fields"] | {"summary": "Invoices (by a person)"}}
    assert conflicts(item, edited) == {
        "summary": {"approved_current": "Invoicing", "live": "Invoices (by a person)", "new": "Invoicing v2"}
    }
    later = {"fields": same["fields"] | {"updated": "2026-11-21T08:00:00.000+0000"}}
    assert set(conflicts(item, later)) == {"updated"}
    iso = {"fields": same["fields"] | {"updated": "2026-11-20T10:00:00+00:00"}}
    assert conflicts(item, iso) == {}  # the same instant in another notation


def test_part_keys_and_retry_after():
    assert broker.effect_key("p1", "jira.write") == "write:p1:jira.write"
    assert broker.effect_key("p1", "jira.write", "E1") == "write:p1:jira.write:E1"
    p = {"body": {"items": [{"ref": "E1"}, {"ref": "S1"}]}}
    assert broker.proposal_item(p, "S1") == {"ref": "S1"} and broker.proposal_item(p, "X") is None
    assert broker.proposal_item({"body": {"text": "x"}}, "E1") is None
    assert _retry_after(httpx.Response(429, headers={"retry-after": "42"})) == 42
    assert _retry_after(httpx.Response(429)) is None


def test_a_value_where_the_field_is_known_to_be_empty_is_a_conflict():
    """INPROOM-338: "not known" is not compared; "known to be empty" is."""
    live = {"fields": {"labels": ["by-a-person"]}}
    unknown = {"fields": {"labels": {"current": None, "new": ["x"]}}}
    empty = {"fields": {"labels": {"current": None, "new": ["x"], "current_empty": True}}}
    assert conflicts(unknown, live) == {}
    assert conflicts(empty, live) == {
        "labels": {"approved_current": None, "live": ["by-a-person"], "new": ["x"]}
    }
    for nothing in ({}, {"labels": None}, {"labels": []}, {"labels": ""}, {"labels": adf("")}):
        assert conflicts(empty, {"fields": nothing}) == {}
