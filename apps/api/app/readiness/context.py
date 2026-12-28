"""The context step of a readiness run (INPROOM-356 / story INPROOM-52): retrieval and `stories.readiness@1`
for one story, as the requester, outside any transaction.

What a model failure means for the run (`Stop.mode`):
- `rules_only`: no model is configured or routed for the task, the project's policy or a missing key refuses
  it: the whole run uses the rules only and says why (a configuration, not a failure);
- `retry`: a retryable error (unavailable, rate limited, timeout): the job is retried a few times, then the
  remaining stories get the rules only and the run is `partial`;
- `partial`: the model budget is spent: the remaining stories get the rules only and the run is `partial`;
- `revoked`: the requester may no longer run it, or the project was archived: the run fails.
Any other refusal (the model refused, the output stayed invalid, the context was too large) costs only that
story's context check, which reads "not checked" with the reason; the run is then `partial` too.
"""

import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.api_errors import ApiError
from app.auth import Principal
from app.readiness import model as rm
from app.readiness.rules import Check, Finding, Story

RULES_ONLY = {
    "MODEL_NOT_CONFIGURED",
    "MODEL_POLICY_DENIED",
    "MODEL_KEY_UNAVAILABLE",
    "MODEL_UNSUPPORTED_CAPABILITY",
    "MODEL_CREDENTIAL_INVALID",
    "SECRET_INTEGRITY",
}
REVOKED = {"NOT_FOUND", "FORBIDDEN", "PROJECT_ARCHIVED"}
PARTIAL = {"MODEL_BUDGET_EXCEEDED"}
KINDS = ["confluence", "upload"]  # project documents: the issues themselves are evidence already


class Stop(Exception):  # noqa: N818 - a control-flow signal
    def __init__(self, mode: str, code: str, detail: str):
        super().__init__(detail)
        self.mode, self.code, self.detail = mode, code, detail


@dataclass
class Outcome:
    check: Check
    findings: list[Finding] = field(default_factory=list)
    dropped: int = 0
    calls: int = 0
    model: str | None = None
    failed: bool = False  # the model failed for this story (the run is partial)


def classify(exc: ApiError) -> str:
    if exc.code in RULES_ONLY:
        return "rules_only"
    if exc.code in REVOKED or exc.status in (403, 404):
        return "revoked"
    if exc.code in PARTIAL:
        return "partial"
    if exc.extra.get("retryable"):
        return "retry"
    return "story"


def _documents(
    principal: Principal, project_id: uuid.UUID, story: Story, trace: str
) -> tuple[list, str | None]:
    """(hits, why there is no evidence) from hybrid retrieval over the project's documents."""
    from app.modules import knowledge
    from app.modules.models import _Internal

    words = rm.query(story)
    if not re.search(r"\w", words):
        return [], "the story has no words to search the documents with"
    try:
        found = knowledge.retrieve(
            _Internal(trace),  # type: ignore[arg-type]
            principal,
            project_id,
            knowledge.RetrieveRequest(query=words, mode="hybrid", top_k=rm.DOCUMENTS, kinds=KINDS),
        )
    except ApiError as exc:
        if exc.code == "QUERY_HAS_NO_TERMS":
            return [], "the story has no words to search the documents with"
        if exc.status in (403, 404):
            raise Stop("revoked", exc.code, "The requester may no longer read the project") from exc
        raise Stop("retry", exc.code, exc.detail or exc.title) from exc
    if found.evidence.status != "sufficient":
        return [], found.evidence.detail
    return found.items, None


def check(
    principal: Principal,
    project_id: uuid.UUID,
    story: Story,
    issues: list[tuple[str, str, str]],
    trace: str,
) -> Outcome:
    """One story's context check. Raises Stop for what concerns the whole run."""
    from app.modules import models as model_runs
    from app.readiness.run import RUN

    hits, why = _documents(principal, project_id, story, trace)
    if why is not None:
        return Outcome(Check("context", "not_checked", f"No relevant project documents: {why}"))
    ev = rm.Evidence()
    rm.story_items(ev, story)
    rm.issue_items(ev, issues)
    rm.document_items(ev, hits)
    sent, scrubbed = rm.request(ev)
    try:
        out = model_runs.run_typed(
            principal,
            project_id,
            rm.STORIES_READINESS,
            sent,
            rm.ReadinessOutput,
            rm.check(ev),
            RUN,
            trace,
            scrubbed,
        )
    except ApiError as exc:
        mode = classify(exc)
        if mode != "story":
            raise Stop(mode, exc.code, exc.detail or exc.title) from exc
        reason = f"The model could not check this story ({exc.code}): analyse again later"
        return Outcome(Check("context", "not_checked", reason), calls=1, failed=True)
    findings, dropped = rm.accept(ev, out.output)
    detail = f"Checked against {ev.documents} document section(s)"
    return Outcome(
        Check("context", "failed" if findings else "passed", detail),
        findings,
        dropped,
        calls=1,
        model=out.model,
    )


def preflight() -> None:
    """Raise Stop("rules_only") when no model is configured or routed for the task: then no story is searched
    for documents either. Policy, keys and budgets are checked by the call itself."""
    from app.models.contract import ModelError
    from app.models.registry import get_models, route

    try:
        models = get_models()
        if not models:
            raise Stop("rules_only", "MODEL_NOT_CONFIGURED", "No model is configured for this deployment")
        route(rm.STORIES_READINESS.name, models)
    except ModelError as exc:
        raise Stop("rules_only", exc.code, exc.detail or exc.code) from exc


def not_checked(reason: str) -> Outcome:
    return Outcome(Check("context", "not_checked", reason))


def linked(
    deps: dict[str, Any], known: dict[str, dict[str, Any]], titles: dict[str, str]
) -> list[tuple[str, str, str]]:
    """(key, relation, title) of the story's visible linked and parent issues, for the evidence."""
    by_key = {str(r.get("key")): i for i, r in known.items() if r.get("key") and not r.get("withheld")}
    out: list[tuple[str, str, str]] = []
    for relation, entries in (
        ("blocks this story", deps.get("blockers", [])),
        ("blocked by this story", deps.get("blocking", [])),
    ):
        for e in entries:
            if e["issue_id"] in titles:
                out.append((e["key"], relation, titles[e["issue_id"]]))
    for e in deps.get("related", []):
        iid = by_key.get(e["key"])
        if iid in titles:
            out.append((e["key"], f"{e['type'] or 'linked'}", titles[iid]))
    parent = deps.get("parent_key")
    if parent and by_key.get(parent) in titles:
        out.append((parent, "parent", titles[by_key[parent]]))
    return out
