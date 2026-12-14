"""What changed between two breakdown submissions (INPROOM-324 / story INPROOM-48, agreed 2026-12-14). Pure.

- `items`: the payload items of a submission against those of the last approved one, by `ref`: added, removed,
  changed (field by field, before and after, the action included) or unchanged. An item either side withholds
  (a hidden source wrote it) is `withheld`: its state is known, its content is not shown.
- `requirements`: one baseline's requirements against another revision's, by number: added, removed and
  changed, with hidden requirements listed as withheld (number and reason, never their text).
"""

from typing import Any

IGNORED = ("node_id", "source_refs", "withheld", "withheld_reason")
STATES = ("added", "removed", "changed", "unchanged", "withheld")


def _flat(item: dict[str, Any]) -> dict[str, Any]:
    """An item as comparable fields: the top-level keys, and each payload field as `fields.<name>`."""
    out = {k: v for k, v in item.items() if k not in IGNORED and k != "fields"}
    for k, v in (item.get("fields") or {}).items():
        out[f"fields.{k}"] = v
    return out


def item_changes(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    a, b = _flat(before), _flat(after)
    return [
        {"field": k, "before": a.get(k), "after": b.get(k)}
        for k in sorted(set(a) | set(b), key=lambda k: (k.startswith("fields."), k))
        if a.get(k) != b.get(k)
    ]


def _brief(item: dict[str, Any]) -> dict[str, Any]:
    return {k: item.get(k) for k in ("ref", "kind", "action", "title", "key")}


def items(current: list[dict[str, Any]], approved: list[dict[str, Any]] | None) -> dict[str, Any]:
    """`current` against `approved` (None when nothing was approved before: every item is added).
    Items are as the reader may see them (`withheld` set where hidden). Returns {items, counts}."""
    before = {i["ref"]: i for i in approved or []}
    now = {i["ref"]: i for i in current}
    out: list[dict[str, Any]] = []
    for ref in [i["ref"] for i in current] + [i["ref"] for i in approved or [] if i["ref"] not in now]:
        old, new = before.get(ref), now.get(ref)
        if new is None:
            state = "removed"
        elif old is None:
            state = "added"
        else:
            state = "changed" if item_changes(old, new) else "unchanged"
        if (old or {}).get("withheld") or (new or {}).get("withheld"):
            shown = new or old
            out.append(
                {
                    "ref": ref,
                    "state": "withheld",
                    "kind": shown["kind"],
                    "action": (new or {}).get("action"),
                    "title": shown["title"] if not shown.get("withheld") else None,
                    "withheld_reason": (new or {}).get("withheld_reason")
                    or (old or {}).get("withheld_reason"),
                    "changes": [],
                }
            )
            continue
        shown = _brief(new or old)  # type: ignore[arg-type]
        out.append(
            shown
            | {
                "state": state,
                "changes": item_changes(old, new) if state == "changed" else [],  # type: ignore[arg-type]
                "withheld_reason": None,
            }
        )
    counts = {s: sum(1 for i in out if i["state"] == s) for s in STATES}
    return {"items": out, "counts": counts}


def requirements(
    before: tuple[list[dict[str, Any]], dict[int, str]], after: tuple[list[dict[str, Any]], dict[int, str]]
) -> dict[str, Any]:
    """Two revisions' requirements, each as (visible {n, kind, text}, {n: reason} hidden), by number."""
    (old_visible, old_hidden), (new_visible, new_hidden) = before, after
    old = {r["n"]: r for r in old_visible}
    new = {r["n"]: r for r in new_visible}
    hidden = {**old_hidden, **new_hidden}
    added, removed, changed = [], [], []
    for n in sorted((set(old) | set(new) | set(old_hidden) | set(new_hidden)) - set(hidden)):
        if n not in old:
            added.append(new[n])
        elif n not in new:
            removed.append(old[n])
        elif (old[n]["text"], old[n]["kind"]) != (new[n]["text"], new[n]["kind"]):
            changed.append({"n": n, "before": old[n], "after": new[n]})
    withheld = [{"n": n, "reason": hidden[n]} for n in sorted(hidden)]
    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "withheld": withheld,
        "counts": {"added": len(added), "removed": len(removed), "changed": len(changed)},
    }
