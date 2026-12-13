"""Rule checks on an analysis (INPROOM-306 / story INPROOM-46, agreed 2026-12-13).

The model extracts cited requirements; these deterministic checks add what a reviewer must look at whatever
the model said: requirements nobody could test, vague words, duplicates, whole categories nobody mentioned,
too little input, low confidence. Each finding says why, quotes what it is about, and cites the same evidence
as the requirement it concerns. Nothing here invents a requirement.
"""

import re
from dataclasses import dataclass, field
from typing import Any

VAGUE = (
    "fast",
    "quickly",
    "quick",
    "user-friendly",
    "user friendly",
    "intuitive",
    "easy",
    "easily",
    "simple",
    "flexible",
    "robust",
    "scalable",
    "seamless",
    "efficient",
    "etc",
    "and so on",
    "as appropriate",
    "as needed",
    "if possible",
    "tbd",
    "tba",
    "state of the art",
    "minimal",
    "sufficient",
    "adequate",
)
_VAGUE = re.compile(r"(?<![\w-])(" + "|".join(re.escape(w) for w in VAGUE) + r")(?![\w-])", re.IGNORECASE)
_TESTABLE = re.compile(
    r"\bgiven\b.*\bwhen\b.*\bthen\b"
    r"|\b(within|at least|at most|no more than|no less than|less than|more than|up to|exactly|before|after)\b"
    r"\s*\d"
    r"|\d+(\.\d+)?\s*(ms|milliseconds?|s|secs?|seconds?|minutes?|mins?|hours?|h|days?|%|percent|kb|mb|gb|tb"
    r"|users?|requests?|rps|items?|characters?|chars?|attempts?|times?|years?|months?|weeks?)\b",
    re.IGNORECASE | re.DOTALL,
)
_ACCEPTANCE = re.compile(r"acceptance|criteria|definition of done", re.IGNORECASE)
CATEGORIES: dict[str, tuple[str, ...]] = {
    "performance": ("performance", "latency", "response time", "throughput", "within", "per second", "load"),
    "security": (
        "security",
        "secure",
        "authenticat",
        "authoriz",
        "permission",
        "role",
        "encrypt",
        "password",
        "sso",
        "access",
    ),
    "availability": ("availability", "uptime", "downtime", "outage", "failover", "recover", "backup", "sla"),
    "data_privacy": (
        "privacy",
        "personal data",
        "pii",
        "gdpr",
        "retention",
        "delete",
        "anonymi",
        "consent",
        "personal",
    ),
    "compliance": ("compliance", "audit", "regulat", "sox", "hipaa", "iso", "policy", "legal"),
}
MIN_WORDS = 25
DUPLICATE_OVERLAP = 0.85


@dataclass
class Finding:
    kind: str
    detail: str
    anchors: list[dict[str, Any]] = field(default_factory=list)
    requirements: list[int] = field(default_factory=list)


def normalize(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def _tokens(text: str) -> set[str]:
    return set(normalize(text).split())


def overlap(a: str, b: str) -> float:
    x, y = _tokens(a), _tokens(b)
    if not x or not y:
        return 0.0
    return len(x & y) / len(x | y)


def testable(text: str, headings: list[str]) -> bool:
    return bool(_TESTABLE.search(text)) or any(_ACCEPTANCE.search(h or "") for h in headings)


def vague_words(text: str) -> list[str]:
    seen: list[str] = []
    for m in _VAGUE.finditer(text):
        word = m.group(1).lower()
        if word not in seen:
            seen.append(word)
    return seen


def check(
    requirements: list[dict[str, Any]],
    *,
    typed_text: str,
    documents: int,
    headings: dict[int, list[str]] | None = None,
) -> list[Finding]:
    """Findings for `requirements` ({n, kind, text, confidence, anchors}). `headings` maps a requirement's n
    to the headings of the sections it cites (an "Acceptance criteria" section makes a requirement
    testable)."""
    headings = headings or {}
    out: list[Finding] = []
    words = len(typed_text.split())
    if documents == 0 and words < MIN_WORDS:
        out.append(
            Finding(
                "insufficient_detail",
                f"The draft has {words} word{'s' if words != 1 else ''} of text and no documents. Describe "
                "who needs what and why, the rules and limits, and how to tell it works, or add documents",
            )
        )
    for r in requirements:
        if r["kind"] == "functional" and not testable(r["text"], headings.get(r["n"], [])):
            out.append(
                Finding(
                    "missing_acceptance_criteria",
                    f"Requirement {r['n']} has no testable criterion (a measurable limit, or "
                    "given/when/then): "
                    f"“{_quote(r['text'])}”",
                    list(r["anchors"]),
                    [r["n"]],
                )
            )
        vague = vague_words(r["text"])
        if vague:
            out.append(
                Finding(
                    "vague_wording",
                    f"Requirement {r['n']} uses {', '.join(f'“{w}”' for w in vague)}, which cannot be "
                    f"tested as written: “{_quote(r['text'])}”",
                    list(r["anchors"]),
                    [r["n"]],
                )
            )
        if r["confidence"] == "low":
            out.append(
                Finding(
                    "low_confidence",
                    f"Requirement {r['n']} was extracted with low confidence; check it against its sources",
                    list(r["anchors"]),
                    [r["n"]],
                )
            )
    out.extend(_duplicates(requirements))
    out.extend(_missing_categories(requirements, typed_text))
    return out


def _duplicates(requirements: list[dict[str, Any]]) -> list[Finding]:
    out, seen = [], set()
    for i, a in enumerate(requirements):
        for b in requirements[i + 1 :]:
            same = normalize(a["text"]) == normalize(b["text"])
            if not (same or overlap(a["text"], b["text"]) >= DUPLICATE_OVERLAP):
                continue
            pair = (a["n"], b["n"])
            if pair in seen:
                continue
            seen.add(pair)
            out.append(
                Finding(
                    "duplicate",
                    f"Requirements {a['n']} and {b['n']} "
                    f"{'are the same' if same else 'say nearly the same'}: "
                    f"“{_quote(a['text'])}”",
                    _merge(a["anchors"], b["anchors"]),
                    [a["n"], b["n"]],
                )
            )
    return out


def _missing_categories(requirements: list[dict[str, Any]], typed_text: str) -> list[Finding]:
    corpus = " ".join([typed_text, *(r["text"] for r in requirements)]).lower()
    missing = [name for name, needles in CATEGORIES.items() if not any(n in corpus for n in needles)]
    labels = {
        "performance": "performance (how fast, how many)",
        "security": "security (who may do what, authentication)",
        "availability": "availability (uptime, recovery)",
        "data_privacy": "data and privacy (what is kept, for how long)",
        "compliance": "compliance (audit, regulation)",
    }
    return [
        Finding("missing_constraint", f"Nothing states {labels[name]}. Add it, or say it does not apply")
        for name in missing
    ]


def _merge(a: list[dict[str, Any]], b: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = list(a)
    for x in b:
        if x not in out:
            out.append(x)
    return out


def _quote(text: str, limit: int = 160) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"
