"""INPROOM-323 (story INPROOM-48 AC 1): the exact Jira changes a breakdown would cause, built
deterministically."""

import json
import uuid

from app.breakdown import payload, published

TARGET = {
    "schema": {
        "project": {"key": "ABC"},
        "issue_types": [
            {"id": "10000", "name": "Epic", "canonical": "epic"},
            {"id": "10001", "name": "Story", "canonical": "story"},
            {"id": "10002", "name": "Sub-task", "canonical": "subtask"},
        ],
    },
    "mapping": {},
}


def node(kind, ref, parent=None, title=None, **extra):
    return {
        "id": uuid.uuid4(),
        "kind": kind,
        "ref": ref,
        "parent_id": parent["id"] if parent else None,
        "title": title or ref,
        "fields": {},
        "match": None,
        "jira_key": None,
    } | extra


def test_creates_carry_type_parent_ref_adf_description_and_required_fields():
    epic = node("epic", "E-1", fields={"goal": "Sign in", "scope": [{"text": "SSO", "cites": [1]}]})
    story = node(
        "story",
        "S-1",
        epic,
        fields={
            "acceptance_criteria": [{"text": "Given SSO", "cites": [1, 2]}],
            "tests": {"negative": [{"text": "Refuses a bad token", "cites": []}]},
            "open_questions": [{"text": "Which IdP?", "cites": [], "assumption": True}],
            "jira_fields": {"customfield_300": "Core", "customfield_301": " "},
        },
    )
    out = payload.build([epic, story], TARGET)
    e, s = out["items"]
    assert (e["action"], e["fields"]["issuetype"], "parent" in e["fields"]) == (
        "create",
        {"id": "10000"},
        False,
    )
    assert s["fields"]["parent"] == {"ref": "E-1"} and s["fields"]["customfield_300"] == "Core"
    assert "customfield_301" not in s["fields"]  # blank values are not sent
    text = json.dumps(s["fields"]["description"])
    assert "Given SSO (requirement 1, 2)" in text and "Negative" in text and "Which IdP? (assumption)" in text
    assert s["fields"]["description"]["type"] == "doc"
    assert out["counts"] == {"create": 2, "update": 0, "reuse": 0, "fields_changed": 4 + 6}


def test_reuse_has_no_body_update_lists_only_changes_and_children_point_at_the_real_key():
    m = {"decision": "reuse", "jira_key": "LEG-1"}
    epic = node("epic", "E-1", title="Sign-in", jira_key="LEG-1", match=m)
    upd = node(
        "story",
        "S-1",
        epic,
        title="Sign in with SSO",
        jira_key="LEG-2",
        match={"decision": "update", "issue": {"summary": "SSO login"}, "changes": ["scope differs"]},
    )
    new = node("story", "S-2", epic, title="Export")
    reuse, update, create = payload.build([epic, upd, new], TARGET)["items"]
    assert reuse == reuse | {"action": "reuse", "key": "LEG-1"} and "fields" not in reuse
    assert update["fields"]["summary"] == {"current": "SSO login", "new": "Sign in with SSO"}
    assert update["fields"]["description"]["current"] is None and update["changes"] == ["scope differs"]
    assert create["fields"]["parent"] == {"key": "LEG-1"}


def test_the_same_tree_always_builds_the_same_payloads():
    epic = node("epic", "E-1", fields={"jira_fields": {"b": "2", "a": "1"}})
    one = json.dumps(payload.build([epic], TARGET), sort_keys=True)
    two = json.dumps(payload.build([dict(epic)], TARGET), sort_keys=True)
    assert one == two and list(payload.build([epic], TARGET)["items"][0]["fields"])[-2:] == ["a", "b"]


def test_items_name_the_requirements_they_were_written_from():
    """INPROOM-324: a reader who may no longer see one of them is shown the item withheld."""
    b = str(uuid.uuid4())
    refs = [{"baseline_id": b, "requirement_n": 2}, {"baseline_id": b, "requirement_n": 1}] * 2
    out = payload.build([node("epic", "E-1", source_refs=refs), node("epic", "E-2")], TARGET)
    assert out["items"][0]["source_refs"] == [
        {"baseline_id": b, "requirement_n": 1},
        {"baseline_id": b, "requirement_n": 2},
    ]
    assert out["items"][1]["source_refs"] == []


def test_published_state_is_every_create_and_update_in_order():
    """INPROOM-338: an update holds only its changed fields; the rest keep what was published before."""
    create = {
        "action": "create",
        "title": "One",
        "fields": {"project": {"key": "ABC"}, "issuetype": {"id": "1"}, "parent": {"key": "ABC-1"}}
        | {"summary": "One", "description": "D", "a": "1", "b": "2"},
    }
    state = published.apply({}, create)
    assert state == {"summary": "One", "description": "D", "a": "1", "b": "2"}
    state = published.apply(
        state, {"action": "update", "title": "Two", "fields": {"summary": {"current": "One", "new": "Two"}}}
    )
    assert state == {"summary": "Two", "description": "D", "a": "1", "b": "2"}
    cleared = {"action": "update", "title": "Two", "fields": {"a": {"current": "1", "new": None}}}
    assert published.apply(state, cleared) == {"summary": "Two", "description": "D", "b": "2"}


def test_a_published_node_updates_only_what_changed_and_names_clears_and_first_values():
    n = node("epic", "E-1", fields={"jira_fields": {"kept": "1", "added": "3"}})
    was = {"summary": "E-1", "description": payload.description({}), "kept": "1", "dropped": "2"}
    out = payload.reconcile(n, {"key": "ABC-1", "content": was})
    assert out["action"] == "update" and out["changed"] == {
        "added": {"current": None, "new": "3", "current_empty": True},
        "dropped": {"current": "2", "new": None},
    }
    same = payload.reconcile(n, {"key": "ABC-1", "content": was | {"added": "3", "dropped": None}})
    assert (same["action"], same["changed"]) == ("reuse", {})


def test_a_taken_value_is_not_sent_until_the_node_changes_again():
    n = node("epic", "E-1", fields={"description": "ours"})
    ours = payload.description(n["fields"])
    content = {"summary": "E-1", "description": "Jira's"}
    was = {"key": "ABC-1", "content": content, "taken": {"description": ours}}
    assert payload.reconcile(n, was)["action"] == "reuse"
    n["fields"] = {"description": "edited"}
    assert payload.reconcile(n, was)["changed"] == {
        "description": {"current": "Jira's", "new": payload.description(n["fields"])}
    }


def test_a_parent_counts_only_where_inproom_knows_what_jira_has():
    n = node("story", "S-1")
    was = {"key": "ABC-2", "content": {"summary": "S-1", "description": payload.description({})}}
    here = node("epic", "E-1") | {"published": {"key": "ABC-1", "action": "reuse"}}
    new = node("epic", "E-2")
    assert payload.reconcile(n, was, here)["action"] == "reuse"
    assert payload.reconcile(n, was | {"parent": "ABC-1"}, here)["action"] == "reuse"
    assert payload.reconcile(n, was | {"parent": "ABC-9"}, here)["changed"] == {
        "parent": {"current": {"key": "ABC-9"}, "new": {"key": "ABC-1"}}
    }
    to = payload.reconcile(n, was | {"parent": "ABC-1"}, new)["changed"]["parent"]["new"]
    assert to == {"ref": new["ref"]}
    taken = was | {"parent": "ABC-9", "taken": {"parent": {"key": "ABC-1"}}}
    assert payload.reconcile(n, taken, here)["action"] == "reuse"
