"""Readiness rules for one story (INPROOM-355 / story INPROOM-52, agreed 2026-12-28). Pure: unit-tested.

A story is read from its stored Jira record (the pinned revision). The rules check what the story itself must
say before work starts. Each check ends `passed`, `failed` (with findings) or `not_checked` (with a reason):
- `criteria`: acceptance criteria exist (the mapped field, else an "Acceptance criteria" section of the
  description), and each one can be tested: long enough, and vague wording only where a measurable form
  (Given/When/Then, a number with a unit or a bound) pins it down (INPROOM-46's wording checks);
- `description`: the story says what it is about, in more than a title;
- `estimate`: the story has story points, when the source maps a points field.
Every finding here leads to *clarification*. The dependency rules are in `graph.py`; the status is combined in
`status()`.
"""

import re
from dataclasses import dataclass, field
from typing import Any

from app.modules.jira_issues import adf_text
from app.requirements.rules import _TESTABLE, vague_words

MIN_DESCRIPTION_WORDS = 10
MIN_CRITERION_WORDS = 4
MAX_TEXT = 20000  # characters of one field considered (and quoted from)
_AC_HEADING = re.compile(r"^\W*(acceptance criteria|acceptance|ac)\W*$", re.IGNORECASE)
_NEXT_HEADING = re.compile(
    r"^\W*(definition of done|dod|notes?|out of scope|testing|test notes|dependencies|risks?|assumptions?|"
    r"open questions?|design|implementation|technical notes?|background|context)\W*$",
    re.IGNORECASE,
)
_BULLET = re.compile(r"^\s*(?:[-*\u2022]|\d+[.)]|\[[ xX]?\])\s*")
STATUS_ORDER = ("review", "clarification", "ready")


@dataclass
class Finding:
    check: str
    kind: str
    leads_to: str  # clarification | review
    detail: str
    citations: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Check:
    check: str
    outcome: str  # passed | failed | not_checked
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"check": self.check, "outcome": self.outcome, "reason": self.reason}


@dataclass
class Story:
    issue_id: str
    key: str
    summary: str
    description: str
    criteria: list[str]  # one entry per criterion, bullets stripped
    criteria_from: str | None  # "field" | "description" | None (none found)
    points: float | None
    points_mapped: bool


def _words(text: str) -> int:
    return len(re.findall(r"\w+", text))


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def _items(text: str) -> list[str]:
    return [_BULLET.sub("", line).strip() for line in _lines(text) if _BULLET.sub("", line).strip()]


def split_description(text: str) -> tuple[str, str | None]:
    """(the description without its acceptance criteria section, that section or None)."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if _AC_HEADING.match(line.strip()):
            end = next(
                (j for j in range(i + 1, len(lines)) if _NEXT_HEADING.match(lines[j].strip())), len(lines)
            )
            section = "\n".join(lines[i + 1 : end]).strip()
            rest = "\n".join(lines[:i] + lines[end:]).strip()
            return rest, section or None
    return text.strip(), None


def story(record: dict[str, Any], mapping: dict[str, Any] | None) -> Story:
    """The story as its stored record has it: summary, description, criteria and points."""
    fields = record.get("fields") or {}
    entries = (mapping or {}).get("fields") or {}

    def field_id(name: str) -> str | None:
        entry = entries.get(name)
        return entry.get("field_id") if isinstance(entry, dict) else None

    description = (adf_text(fields.get("description")) or "")[:MAX_TEXT]
    description, section = split_description(description)
    criteria_id = field_id("acceptance_criteria")
    mapped = (adf_text(fields.get(criteria_id)) or "")[:MAX_TEXT].strip() if criteria_id else ""
    if mapped:
        criteria, origin = _items(mapped), "field"
    elif section:
        criteria, origin = _items(section), "description"
    else:
        criteria, origin = [], None
    points_id = field_id("story_points")
    points = fields.get(points_id) if points_id else None
    return Story(
        issue_id=str(record.get("id")),
        key=str(record.get("key") or ""),
        summary=str(fields.get("summary") or "")[:500],
        description=description,
        criteria=criteria,
        criteria_from=origin,
        points=float(points) if isinstance(points, int | float) and not isinstance(points, bool) else None,
        points_mapped=points_id is not None,
    )


def _quote(text: str, limit: int = 160) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


def untestable(criterion: str) -> str | None:
    """Why one acceptance criterion cannot be tested as written, or None."""
    if _words(criterion) < MIN_CRITERION_WORDS:
        return "too short to test"
    vague = vague_words(criterion)
    if vague and not _TESTABLE.search(criterion):
        return "vague wording with nothing measurable: " + ", ".join(f'"{w}"' for w in vague)
    return None


def check(s: Story) -> tuple[list[Check], list[Finding]]:
    """The story's own checks: criteria, description and estimate."""
    checks: list[Check] = []
    findings: list[Finding] = []
    field_name = "acceptance_criteria" if s.criteria_from == "field" else "description"
    if not s.criteria:
        findings.append(
            Finding(
                "criteria",
                "missing_criteria",
                "clarification",
                'The story has no acceptance criteria: neither the mapped field nor an "Acceptance criteria" '
                "section of the description holds any",
                [{"type": "story", "key": s.key, "field": "acceptance_criteria"}],
            )
        )
        checks.append(Check("criteria", "failed"))
    else:
        bad = 0
        for n, criterion in enumerate(s.criteria, start=1):
            why = untestable(criterion)
            if why:
                bad += 1
                findings.append(
                    Finding(
                        "criteria",
                        "untestable_criterion",
                        "clarification",
                        f"Acceptance criterion {n} cannot be tested as written ({why}): "
                        f'"{_quote(criterion)}"',
                        [{"type": "story", "key": s.key, "field": field_name, "item": n}],
                    )
                )
        checks.append(Check("criteria", "failed" if bad else "passed"))
    words = _words(s.description)
    if words < MIN_DESCRIPTION_WORDS:
        findings.append(
            Finding(
                "description",
                "missing_description" if words == 0 else "too_little_text",
                "clarification",
                "The story has no description"
                if words == 0
                else f"The description has {words} word(s): too little to say what the story is about",
                [{"type": "story", "key": s.key, "field": "description"}],
            )
        )
        checks.append(Check("description", "failed"))
    else:
        checks.append(Check("description", "passed"))
    if not s.points_mapped:
        checks.append(Check("estimate", "not_checked", "The Jira source maps no story points field"))
    elif s.points is None:
        findings.append(
            Finding(
                "estimate",
                "not_estimated",
                "clarification",
                "The story has no story points",
                [{"type": "story", "key": s.key, "field": "story_points"}],
            )
        )
        checks.append(Check("estimate", "failed"))
    else:
        checks.append(Check("estimate", "passed"))
    return checks, findings


def status(findings: list[Finding]) -> str:
    """review if anything needs a decision, else clarification if anything is missing, else ready."""
    leads = {f.leads_to for f in findings}
    return next((s for s in STATUS_ORDER[:2] if s in leads), "ready")
