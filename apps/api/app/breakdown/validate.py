"""Check a draft node against its tree's target Jira project (INPROOM-313 / story INPROOM-47). Pure.

`target` is what the tree knows about the Jira project it would publish to: the schema snapshot it pinned and
the source's effective issue type mapping, or None when the tree has no target. Each finding is
`{code, detail}`; an empty list means the node is ready as far as the schema goes.
"""

from typing import Any

# Fields the publisher (INPROOM-49) always fills itself: never the author's job.
PUBLISHER_FILLS = frozenset({"summary", "issuetype", "project", "description", "parent", "reporter"})
PREFERRED_NAME = {"epic": "epic", "story": "story", "subtask": "sub-task"}


def issue_type_ids(kind: str, target: dict[str, Any]) -> list[str]:
    """Every issue type of the project mapped to the kind: an existing issue reused or updated as this kind
    must still be one of them (INPROOM-337)."""
    mapping = target.get("mapping") or {}
    return sorted(
        t["id"]
        for t in target["schema"].get("issue_types", [])
        if mapping.get(t["id"], t.get("canonical")) == kind
    )


def issue_type_for(kind: str, target: dict[str, Any]) -> dict[str, Any] | None:
    """The Jira issue type a node of this kind would be created as: one mapped to the kind, preferring the
    conventional name, then the lowest id (stable)."""
    mapping = target.get("mapping") or {}
    types = [
        t for t in target["schema"].get("issue_types", []) if mapping.get(t["id"], t.get("canonical")) == kind
    ]
    if not types:
        return None
    preferred = [t for t in types if t["name"].lower().replace("subtask", "sub-task") == PREFERRED_NAME[kind]]
    return sorted(preferred or types, key=lambda t: (len(t["id"]), t["id"]))[0]


def validate(kind: str, fields: dict[str, Any], target: dict[str, Any] | None) -> list[dict[str, Any]]:
    if target is None or not target.get("schema"):
        return [
            {
                "code": "NO_JIRA_SCHEMA",
                "detail": "No Jira project is linked as the target: "
                "checked against the default hierarchy only",
            }
        ]
    itype = issue_type_for(kind, target)
    if itype is None:
        return [
            {
                "code": "ISSUE_TYPE_MISSING",
                "detail": f"The Jira project {target['schema']['project']['key']} has no issue type mapped "
                f"to {kind}; map one in the Jira source settings",
            }
        ]
    meta = next((c for c in target["schema"].get("create_fields") or [] if c["id"] == itype["id"]), None)
    if meta is None or meta.get("unavailable"):
        return [
            {
                "code": "REQUIRED_FIELDS_UNKNOWN",
                "detail": f"Jira's create screen for {itype['name']} could not be read; discover the schema "
                "again before publishing",
            }
        ]
    filled = {k for k, v in (fields.get("jira_fields") or {}).items() if str(v).strip()}
    return [
        {
            "code": "REQUIRED_FIELD_UNFILLED",
            "detail": f"Jira requires {f['name']} ({f['id']}) on {itype['name']}: set it in jira_fields",
            "field": f["id"],
        }
        for f in meta["fields"]
        if f["required"] and not f["has_default"] and f["id"] not in PUBLISHER_FILLS and f["id"] not in filled
    ]
