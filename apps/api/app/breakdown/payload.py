"""The exact Jira changes a breakdown would cause (INPROOM-323 / story INPROOM-48, agreed 2026-12-14). Pure.

`build` turns the tree's nodes (in tree order, as the reader may see them) into one item per node:
- `create`: the Jira REST v3 create body: project, issue type, summary, description (Atlassian Document
  Format, from the work item contract, each entry with its citations), parent and the required fields set in
  `jira_fields`. A parent not in Jira yet is named by its `ref`; INPROOM-49 resolves it to the created key;
- `update` (a MIGRATION decision to update an existing issue): only the fields that change, each with the
  inventory's current value next to the new one (`null` when the inventory does not hold it);
- `reuse`: the existing issue's key, and nothing to send.
A node an earlier approval published (INPROOM-334) is a reuse of that issue, or, when edited since, an update
of the fields that changed, each with the published value as its current one.
A reuse or an update also names the issue types the kind maps to: the issue must still be one (INPROOM-337).
The output is deterministic, so the same tree always hashes the same (INPROOM-43 proposals).
"""

from typing import Any

from app.breakdown.plan import issue_key, matched, node_action
from app.breakdown.validate import issue_type_for, issue_type_ids

TEXT_SECTIONS = (("user_problem", "User problem"), ("goal", "Goal"))
LIST_SECTIONS = (
    ("scope", "Scope"),
    ("non_goals", "Non-goals"),
    ("dependencies", "Dependencies"),
    ("risks", "Risks"),
    ("implementation_plan", "Implementation plan"),
    ("interfaces", "Interfaces"),
    ("expected_results", "Expected results"),
    ("acceptance_criteria", "Acceptance criteria"),
    ("done_criteria", "Done criteria"),
    ("evidence_needed", "Evidence needed"),
    ("open_questions", "Open questions"),
    ("assumptions", "Assumptions"),
)
TEST_KINDS = ("positive", "negative", "boundary", "security", "integration", "regression")


def _text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


def _paragraph(value: str) -> dict[str, Any]:
    return {"type": "paragraph", "content": [_text(value)]}


def _heading(value: str, level: int = 3) -> dict[str, Any]:
    return {"type": "heading", "attrs": {"level": level}, "content": [_text(value)]}


def _entry(item: dict[str, Any]) -> str:
    cites = [n for n in item.get("cites") or [] if n != 0]
    suffix = []
    if cites:
        suffix.append("requirement " + ", ".join(str(n) for n in sorted(cites)))
    if item.get("assumption"):
        suffix.append("assumption")
    return item["text"] + (f" ({'; '.join(suffix)})" if suffix else "")


def _bullets(items: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "type": "bulletList",
        "content": [{"type": "listItem", "content": [_paragraph(_entry(i))]} for i in items],
    }


def description(fields: dict[str, Any]) -> dict[str, Any]:
    """The issue description as an ADF document, sections in the contract's order; empty ones left out."""
    content: list[dict[str, Any]] = []
    if (fields.get("description") or "").strip():
        content.append(_paragraph(fields["description"].strip()))
    for key, label in TEXT_SECTIONS:
        if (fields.get(key) or "").strip():
            content += [_heading(label), _paragraph(fields[key].strip())]
    for key, label in LIST_SECTIONS:
        if fields.get(key):
            content += [_heading(label), _bullets(fields[key])]
        if key == "acceptance_criteria":  # tests follow the acceptance criteria
            tests = fields.get("tests") or {}
            kinds = [k for k in TEST_KINDS if tests.get(k)]
            if kinds:
                content.append(_heading("Tests"))
                for k in kinds:
                    content += [_heading(k.capitalize(), 4), _bullets(tests[k])]
    if fields.get("confidence"):
        content.append(_paragraph(f"Confidence: {fields['confidence']}"))
    return {"type": "doc", "version": 1, "content": content or [_paragraph(" ")]}


def parent_of(parent: dict[str, Any] | None) -> dict[str, Any] | None:
    if parent is None:
        return None
    if key := issue_key(parent):
        return {"key": key}
    return {"ref": parent["ref"]}


def _extra(fields: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in sorted((fields.get("jira_fields") or {}).items()) if str(v).strip()}


def reconcile(
    node: dict[str, Any], published: dict[str, Any], parent: dict[str, Any] | None = None
) -> dict[str, Any]:
    """INPROOM-334: a node published by an earlier approval, against what that publishing left in Jira
    (`published.content`). Unchanged: reuse its issue. Changed: update only the changed fields, each with the
    published value as its current one; a field taken out of the node is cleared (`new` null). A field never
    published is `current_empty`: the adapter refuses the update if Jira holds a value (INPROOM-338).
    Where a person took Jira's value (`taken`, INPROOM-340), nothing is sent while the node still holds what
    it held then. The parent (`parent`, the parent node) counts when INPROOM knows what Jira has.
    Returns `published` with `action` and `changed`."""
    fields = node.get("fields") or {}
    now = {"summary": node["title"], "description": description(fields)} | _extra(fields)
    was, taken = dict(published["content"]), published.get("taken") or {}
    if "parent" in published:
        now |= {"parent": place} if (place := parent_of(parent)) else {}
        was |= {"parent": {"key": published["parent"]}} if published["parent"] else {}
    changed: dict[str, Any] = {}
    for k in sorted(now.keys() | was.keys()):
        if now.get(k) != was.get(k) and not (k in taken and taken[k] == now.get(k)):
            changed[k] = {"current": was.get(k), "new": now.get(k)}
            if was.get(k) is None:
                changed[k]["current_empty"] = True
    return published | {"action": "update" if changed else "reuse", "changed": changed}


def _cited(node: dict[str, Any]) -> list[tuple[str, int]]:
    return sorted({(str(r["baseline_id"]), r["requirement_n"]) for r in node.get("source_refs") or []})


def build(nodes: list[dict[str, Any]], target: dict[str, Any]) -> dict[str, Any]:
    """`nodes` in tree order with `fields`, `match`, `jira_key`, `ref`, `parent_id`; `target` with a schema.
    Returns {items, counts}."""
    by_id = {n["id"]: n for n in nodes}
    items: list[dict[str, Any]] = []
    counts = {"create": 0, "update": 0, "reuse": 0, "fields_changed": 0}
    project_key = target["schema"]["project"]["key"]
    for n in nodes:
        action = node_action(n)
        fields = n.get("fields") or {}
        parent = by_id.get(n.get("parent_id"))
        base = {
            "ref": n["ref"],
            "node_id": str(n["id"]),
            "kind": n["kind"],
            "action": action,
            "title": n["title"],
            # the requirements it was written from: a reader who may no longer see one is shown it withheld
            "source_refs": [{"baseline_id": b, "requirement_n": k} for b, k in _cited(n)],
        }
        counts[action] += 1
        itype = issue_type_for(n["kind"], target)
        if action != "create":
            # the existing issue must still be one of the kind's issue types when it is used (INPROOM-337)
            base |= {
                "issue_type": itype["name"] if itype else None,
                "issue_type_ids": issue_type_ids(n["kind"], target),
            }
        if action == "reuse":
            items.append(base | {"key": issue_key(n)})
            continue
        extra = _extra(fields)
        if action == "update" and not matched(n):  # published by an earlier approval (INPROOM-334)
            changed = n["published"]["changed"]
            counts["fields_changed"] += len(changed)
            # every changed field's current value is known (what was published): a human edit conflicts
            items.append(base | {"key": issue_key(n), "fields": changed, "changes": [], "seen_updated": None})
            continue
        if action == "update":
            issue = (n.get("match") or {}).get("issue") or {}
            changed: dict[str, Any] = {}
            if issue.get("summary") != n["title"]:
                changed["summary"] = {"current": issue.get("summary"), "new": n["title"]}
            changed["description"] = {"current": None, "new": description(fields)}  # not in the inventory
            for k, v in extra.items():
                changed[k] = {"current": None, "new": v}
            counts["fields_changed"] += len(changed)
            items.append(
                base
                | {
                    "key": n["jira_key"],
                    "fields": changed,
                    "changes": list((n.get("match") or {}).get("changes") or []),
                    # the inventory time the approval saw: a later edit in Jira is a conflict (INPROOM-330)
                    "seen_updated": (n.get("match") or {}).get("issue_updated_at"),
                }
            )
            continue
        body: dict[str, Any] = {
            "project": {"key": project_key},
            "issuetype": {"id": itype["id"]} if itype else None,
            "summary": n["title"],
            "description": description(fields),
        }
        if (p := parent_of(parent)) is not None:
            body["parent"] = p
        body |= extra
        counts["fields_changed"] += len(body)
        items.append(base | {"issue_type": itype["name"] if itype else None, "fields": body})
    return {"items": items, "counts": counts}
