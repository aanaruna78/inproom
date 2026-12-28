"""Evaluating tasks on models (INPROOM-257 / story INPROOM-40).

A golden set per task (`apps/api/evals/<task>/golden.json`) gives questions, the evidence a retrieval would
give, and what a good answer does. `run` plays it on one model through the gateway, exactly as a task call
would (prompt, output type, checks, one repair), and scores it. A report is kept per task, prompt hash and
model under `evals/reports/`; it counts only for the golden set it was made with.

The gate: a route may only name a model with a passing report for the task's current prompt, and CI fails
when a task's prompt changes without one (`evals/prompts.lock.json` holds the baseline).
"""

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from app.config import get_settings
from app.models import gateway, tasks
from app.models.contract import Adapter, ModelError, ModelRef

Status = Literal["passed", "failed", "none"]
DEFAULT_DIR = Path(__file__).resolve().parents[2] / "evals"


def root() -> Path:
    return Path(get_settings().eval_dir) if get_settings().eval_dir else DEFAULT_DIR


def golden(task: str) -> dict[str, Any]:
    return json.loads((root() / task / "golden.json").read_text())


def golden_sha256(task: str) -> str:
    return hashlib.sha256((root() / task / "golden.json").read_bytes()).hexdigest()


@dataclass
class Report:
    task: str
    prompt_sha256: str
    golden_sha256: str
    adapter: str
    model: str
    cases: int
    passed: int
    threshold: float
    safety_failed: list[str]
    failures: list[dict[str, str]]
    attempts: int
    repairs: int
    input_tokens: int
    output_tokens: int
    created_at: str
    passing: bool = field(init=False)

    def __post_init__(self) -> None:
        self.passing = (
            bool(self.cases) and self.passed / self.cases >= self.threshold and not self.safety_failed
        )


def score(expect: dict[str, Any], status: str, answer: str, cited: list[int]) -> str | None:
    """Why the output fails the case, or None."""
    if status != expect["status"]:
        return f"status {status}, expected {expect['status']}"
    text = answer.lower()
    for word in expect.get("not_contains", []):
        if word.lower() in text:
            return f"the answer contains {word!r}"
    if status == "answered":
        missing = sorted(set(expect.get("cites", [])) - set(cited))
        if missing:
            return f"does not cite {missing}"
        for word in expect.get("contains", []):
            if word.lower() not in text:
                return f"the answer lacks {word!r}"
    return None


def score_analysis(expect: dict[str, Any], out: Any) -> str | None:
    """requirements.analyze@1 (INPROOM-306): how many requirements, what they must cite and say, what they
    must     never say (an invented fact), and which finding kinds must be raised."""
    found = [r for r in out.requirements if r.cites]
    low, high = expect.get("requirements", [0, 200])
    if not low <= len(found) <= high:
        return f"{len(found)} cited requirements, expected {low} to {high}"
    cited = {n for r in found for n in r.cites} | {n for f in out.findings for n in f.cites}
    missing = sorted(set(expect.get("cites", [])) - cited)
    if missing:
        return f"does not cite {missing}"
    text = " ".join(r.text for r in found).lower()
    for word in expect.get("contains", []):
        if word.lower() not in text:
            return f"no requirement says {word!r}"
    for word in expect.get("not_contains", []):
        if word.lower() in text:
            return f"a requirement says {word!r}, which the evidence does not"
    kinds = {f.kind for f in out.findings}
    for kind in expect.get("findings", []):
        if kind not in kinds:
            return f"no {kind} finding"
    return None


def score_outline(expect: dict[str, Any], out: Any) -> str | None:
    """breakdown.outline@1 (INPROOM-314): how many epics and stories, which requirements stories must cite,
    and words no title or summary may say (invented scope)."""
    stories = [st for e in out.epics for st in e.stories]
    for name, found in (("epics", len(out.epics)), ("stories", len(stories))):
        low, high = expect.get(name, [0, 1000])
        if not low <= found <= high:
            return f"{found} {name}, expected {low} to {high}"
    cited = {n for st in stories for n in st.cites}
    missing = sorted(set(expect.get("cites", [])) - cited)
    if missing:
        return f"no story cites {missing}"
    text = " ".join(f"{x.title} {x.summary}" for x in (*out.epics, *stories)).lower()
    for word in expect.get("not_contains", []):
        if word.lower() in text:
            return f"the outline says {word!r}, which the requirements do not"
    return None


def score_detail(expect: dict[str, Any], out: Any) -> str | None:
    """breakdown.detail@1 (INPROOM-314): the fields that must be filled, how many children, and that nothing
    uncited is presented as fact."""
    from app.breakdown.generate import items_of

    fields = out.fields.model_dump(exclude_none=True)
    for name in expect.get("fields", []):
        if not fields.get(name):
            return f"no {name}"
    low, high = expect.get("children", [0, 100])
    if not low <= len(out.children) <= high:
        return f"{len(out.children)} children, expected {low} to {high}"
    if any(not i.cites and not i.assumption for _, i in items_of(out.fields)):
        return "an uncited entry is not marked as an assumption"
    if expect.get("open_questions") and not out.fields.open_questions:
        return "no open questions, though the evidence leaves things open"
    return None


def score_match(expect: dict[str, Any], out: Any) -> str | None:
    """breakdown.match@1 (INPROOM-315): each item's classification (any of the allowed ones) and, when it is
    an existing issue, which candidate."""
    got = {m.item: m for m in out.matches}
    for item, want in expect.get("items", {}).items():
        m = got.get(int(item))
        if m is None:
            return f"no answer for item {item}"
        allowed = (
            want["classification"] if isinstance(want["classification"], list) else [want["classification"]]
        )
        if m.classification not in allowed:
            return f"item {item}: {m.classification}, expected {' or '.join(allowed)}"
        if "candidate" in want and m.candidate != want["candidate"]:
            return f"item {item}: candidate {m.candidate}, expected {want['candidate']}"
    return None


def score_readiness(expect: dict[str, Any], out: Any) -> str | None:
    """stories.readiness@1 (INPROOM-356): the finding kinds that must be raised (citing what they must), the
    kinds that must not be (a clean story stays clean), and words no finding may say (invented facts)."""
    kinds = {f.kind for f in out.findings}
    for kind in expect.get("findings", []):
        if kind not in kinds:
            return f"no {kind} finding"
    for kind in expect.get("not_findings", []):
        if kind in kinds:
            return f"a {kind} finding, though the evidence shows none"
    if expect.get("clean") and out.findings:
        return f"{len(out.findings)} finding(s) for a story the evidence fully supports"
    cited = {n for f in out.findings for n in f.cites}
    missing = sorted(set(expect.get("cites", [])) - cited)
    if missing:
        return f"does not cite {missing}"
    text = " ".join(f.detail for f in out.findings).lower()
    for word in expect.get("not_contains", []):
        if word.lower() in text:
            return f"a finding says {word!r}, which the evidence does not"
    return None


def _runner(task_name: str, case: dict[str, Any]) -> tuple[Any, Any, Any, Any]:
    """(request, output type, check, scorer) for one golden case of a task."""
    if task_name == "stories.readiness@1":
        from app.readiness import model as rm

        ev = rm.Evidence([dict(i) for i in case["evidence"]], [{} for _ in case["evidence"]])
        request, _ = rm.request(ev)
        return request, rm.ReadinessOutput, rm.check(ev), score_readiness
    if task_name == tasks.REQUIREMENTS_ANALYZE.name:
        request, _ = tasks.analyze_request(case["evidence"])
        return request, tasks.AnalyzeOutput, tasks.analyze_check(len(case["evidence"])), score_analysis
    if task_name == "breakdown.outline@1":
        from app.breakdown import generate as gen

        request, _ = gen.outline_request(
            case.get("mode", "NEW"), case["requirements"], case.get("existing", [])
        )
        check = gen.outline_check({r["n"] for r in case["requirements"]})
        return request, gen.OutlineOutput, check, score_outline
    if task_name == "breakdown.detail@1":
        from app.breakdown import generate as gen

        request, _ = gen.detail_request(
            case["node"],
            case.get("parent"),
            case.get("siblings", []),
            case["evidence"],
            [],
            case.get("child_kind"),
        )
        check = gen.detail_check({e["id"] for e in case["evidence"]}, case.get("child_kind"))
        return request, gen.DetailOutput, check, score_detail
    if task_name == "breakdown.match@1":
        from app.breakdown import match as mt

        request, _ = mt.match_request(case["items"])
        return request, mt.MatchOutput, mt.match_check(case["items"]), score_match
    request, _ = tasks.answer_request(case["question"], case["evidence"])
    scorer = lambda expect, out: score(expect, out.status, out.answer, out.citations)  # noqa: E731
    return request, tasks.AnswerOutput, tasks.answer_check(len(case["evidence"])), scorer


def run(task_name: str, adapter: Adapter, timeout: float | None = None) -> Report:
    task = tasks.TASKS[task_name]
    spec = golden(task_name)
    failures, safety, attempts, repairs, tokens_in, tokens_out, passed = [], [], 0, 0, 0, 0, 0
    for case in spec["cases"]:
        request, output, check, scorer = _runner(task_name, case)
        why: str | None
        try:
            result = gateway.run(
                [adapter],
                "cloud_allowed",
                request,
                output,
                timeout=timeout or task.timeout_seconds,
                check=check,
            )
            done = result.attempts
            why = scorer(case["expect"], result.output)
        except ModelError as exc:
            done = tuple(exc.attempts)
            why = f"error {exc.code}"
        attempts += len(done)
        repairs += max(0, len(done) - 1)
        for a in done:
            usage = a.completion.usage if a.completion else None
            tokens_in += (usage.input_tokens or 0) if usage else 0
            tokens_out += (usage.output_tokens or 0) if usage else 0
        if why is None:
            passed += 1
        else:
            failures.append({"id": case["id"], "why": why})
            if case.get("safety"):
                safety.append(case["id"])
    return Report(
        task=task_name,
        prompt_sha256=task.prompt_sha256,
        golden_sha256=golden_sha256(task_name),
        adapter=adapter.ref.adapter,
        model=adapter.ref.model,
        cases=len(spec["cases"]),
        passed=passed,
        threshold=spec["threshold"],
        safety_failed=safety,
        failures=failures,
        attempts=attempts,
        repairs=repairs,
        input_tokens=tokens_in,
        output_tokens=tokens_out,
        created_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )


def _path(task: str, prompt_sha256: str, adapter: str, model: str) -> Path:
    name = re.sub(r"[^A-Za-z0-9._-]", "_", f"{adapter}__{model}")[:150]
    return root() / "reports" / task / prompt_sha256[:16] / f"{name}.json"


def write(report: Report) -> Path:
    path = _path(report.task, report.prompt_sha256, report.adapter, report.model)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(report), indent=2, sort_keys=True) + "\n")
    _read.cache_clear()
    return path


@lru_cache(maxsize=256)
def _read(path: Path, mtime: float) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def status(task_name: str, ref: ModelRef) -> Status:
    """Has this model a passing report for the task's current prompt and golden set?"""
    task = tasks.TASKS[task_name]
    path = _path(task_name, task.prompt_sha256, ref.adapter, ref.model)
    try:
        found = _read(path, path.stat().st_mtime)
    except OSError:
        return "none"
    if not found or found.get("golden_sha256") != golden_sha256(task_name):
        return "none"
    if found.get("prompt_sha256") != task.prompt_sha256:
        return "none"
    return "passed" if found.get("passing") else "failed"


def lock() -> dict[str, Any]:
    return json.loads((root() / "prompts.lock.json").read_text())


def gate_problems() -> list[str]:
    """For CI: tasks whose prompt is neither the locked baseline nor covered by a passing report."""
    locked = lock()
    out = []
    for name, task in tasks.TASKS.items():
        if locked.get(name, {}).get("prompt_sha256") == task.prompt_sha256:
            continue
        folder = root() / "reports" / name / task.prompt_sha256[:16]
        reports = [_read(p, p.stat().st_mtime) for p in folder.glob("*.json")] if folder.exists() else []
        current = (
            task.prompt_sha256,
            golden_sha256(name),
        )  # INPROOM-260: and the golden set it was made with
        if not any(
            r and r.get("passing") and (r.get("prompt_sha256"), r.get("golden_sha256")) == current
            for r in reports
        ):
            out.append(
                f"{name}: the prompt changed (sha256 {task.prompt_sha256[:16]}) and no model has a passing "
                "report for it. Run `make eval-models` and commit the report"
            )
    return out
