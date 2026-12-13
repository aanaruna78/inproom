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


def run(task_name: str, adapter: Adapter, timeout: float | None = None) -> Report:
    task = tasks.TASKS[task_name]
    spec = golden(task_name)
    failures, safety, attempts, repairs, tokens_in, tokens_out, passed = [], [], 0, 0, 0, 0, 0
    analyze = task_name == tasks.REQUIREMENTS_ANALYZE.name
    for case in spec["cases"]:
        if analyze:
            request, _ = tasks.analyze_request(case["evidence"])
        else:
            request, _ = tasks.answer_request(case["question"], case["evidence"])
        why: str | None
        try:
            result = gateway.run(
                [adapter],
                "cloud_allowed",
                request,
                tasks.AnalyzeOutput if analyze else tasks.AnswerOutput,
                timeout=timeout or task.timeout_seconds,
                check=(tasks.analyze_check if analyze else tasks.answer_check)(len(case["evidence"])),
            )
            done = result.attempts
            out = result.output
            if analyze:
                why = score_analysis(case["expect"], out)
            else:
                why = score(case["expect"], out.status, out.answer, out.citations)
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
