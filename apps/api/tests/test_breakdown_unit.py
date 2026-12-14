"""INPROOM-313 (story INPROOM-47 AC 7, 8): parent rules, refs, schema validation, the write-plan preview."""

import uuid

import pytest
from pydantic import ValidationError

from app.breakdown import plan
from app.breakdown.contract import CHILD_OF, NodeFields
from app.breakdown.validate import issue_type_for, validate


def schema(create=None):
    types = [
        {"id": "1", "name": "Epic", "canonical": "epic"},
        {"id": "2", "name": "Story", "canonical": "story"},
        {"id": "3", "name": "Sub-task", "canonical": "subtask"},
        {"id": "9", "name": "Feature", "canonical": "other"},
    ]
    base = [
        {"id": "summary", "name": "Summary", "required": True, "has_default": False},
        {"id": "reporter", "name": "Reporter", "required": True, "has_default": True},
        {"id": "parent", "name": "Parent", "required": True, "has_default": False},
    ]
    return {
        "project": {"key": "ABC"},
        "issue_types": types,
        "create_fields": create or [{"id": t["id"], "name": t["name"], "fields": list(base)} for t in types],
    }


def target(**over):
    t = {
        "schema": schema(),
        "mapping": {},
        "status": "ACTIVE",
        "capabilities": {"permissions": {"CREATE_ISSUES": True}},
        "write_mode": "draft_only",
        "schema_version": 3,
    }
    return t | over


def test_validation_follows_issue_types_mapping_and_required_fields():
    t = target()
    assert CHILD_OF == {"epic": None, "story": "epic", "subtask": "story"}
    assert [validate(k, {}, t) for k in ("epic", "story", "subtask")] == [[], [], []]  # publisher fills these
    assert validate("epic", {}, None)[0]["code"] == "NO_JIRA_SCHEMA"
    # the project's mapping wins over the detected type, and a missing kind is named
    assert validate("epic", {}, target(mapping={"1": "story"}))[0]["code"] == "ISSUE_TYPE_MISSING"
    assert issue_type_for("epic", target(mapping={"1": "story", "9": "epic"}))["name"] == "Feature"
    extra = schema()
    extra["create_fields"][1]["fields"].append(
        {"id": "customfield_7", "name": "Team", "required": True, "has_default": False}
    )
    t = target(schema=extra)
    [finding] = validate("story", {}, t)
    assert (finding["code"], finding["field"]) == ("REQUIRED_FIELD_UNFILLED", "customfield_7")
    assert validate("story", {"jira_fields": {"customfield_7": "  "}}, t) == [finding]  # blank is not filled
    assert validate("story", {"jira_fields": {"customfield_7": "Core"}}, t) == []
    extra["create_fields"][1] = {"id": "2", "name": "Story", "fields": [], "unavailable": True}
    assert validate("story", {}, t)[0]["code"] == "REQUIRED_FIELDS_UNKNOWN"


def test_refs_are_deterministic_and_the_contract_is_bounded():
    assert plan.make_ref(None, "epic", "1,2") == plan.make_ref(None, "epic", "1,2")
    assert plan.make_ref(None, "epic", "1,2") != plan.make_ref("E-x", "epic", "1,2")
    assert (
        plan.make_ref("E-x", "story", "3").startswith("S-") and len(plan.make_ref(None, "story", "3")) == 18
    )
    NodeFields(acceptance_criteria=[{"text": "Given a user, when ..., then ...", "cites": [1]}])
    for bad in (
        {"acceptance_criteria": [{"text": ""}]},
        {"acceptance_criteria": [{"text": "x"}] * 51},
        {"unknown": "x"},
        {"tests": {"smoke": []}},
        {"confidence": "certain"},
    ):
        with pytest.raises(ValidationError):
            NodeFields(**bad)


def node(kind, parent=None, **over):
    n = {"id": uuid.uuid4(), "kind": kind, "ref": f"{kind}-{uuid.uuid4().hex[:4]}", "title": kind}
    return n | {"parent_id": parent["id"] if parent else None, "validation": []} | over


def test_the_plan_lists_every_node_and_blocks_with_reasons():
    epic = node("epic")
    story = node("story", epic)
    sub = node("subtask", story, jira_key="ABC-9", match={"decision": "reuse"})
    p = plan.build([epic, story, sub], target(), 3)
    assert p["ready"] and p["jira_writes"] == 0 and p["counts"] == {"create": 2, "update": 0, "reuse": 1}
    assert [(i["action"], i["issue_type"], i["parent_ref"]) for i in p["items"]] == [
        ("create", "Epic", None),
        ("create", "Story", epic["ref"]),
        ("reuse", "Sub-task", story["ref"]),
    ]
    codes = lambda p: sorted(b["code"] for b in p["blockers"])  # noqa: E731
    assert codes(plan.build([], None, None)) == ["EMPTY_TREE", "NO_TARGET"]
    blocked = target(
        status="PAUSED", write_mode="read_only", capabilities={"permissions": {}}, schema_version=4
    )
    assert codes(plan.build([epic], blocked, 3)) == [
        "NO_WRITE_PERMISSION",
        "PROJECT_READ_ONLY",
        "SCHEMA_CHANGED",
        "SOURCE_PAUSED",
    ]
    bad = node("story", epic, validation=[{"code": "REQUIRED_FIELD_UNFILLED", "detail": "Team"}])
    p = plan.build([epic, bad], target(), 3)
    assert (
        not p["ready"]
        and not p["blockers"]
        and p["items"][1]["blockers"][0]["code"] == "REQUIRED_FIELD_UNFILLED"
    )
