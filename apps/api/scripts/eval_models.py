"""`make eval-models`: play each task's golden set on the models in INPROOM_MODELS and write a report per
task, prompt and model under apps/api/evals/reports/ (INPROOM-257). Commit the reports: a route may only name
a model with a passing one, and CI fails when a prompt changes without one.

Optional, never part of CI: it calls REAL providers with the configured keys (or a local model), sends only
the synthetic golden text, and COSTS MONEY on a paid API (8 short calls per model and task, plus repairs).
MODEL=name limits it to one model. It prints scores and token counts, never keys or text.
"""

import os
import sys

from app.models import evaluation, tasks
from app.models.registry import get_models


def main() -> int:
    only = os.environ.get("MODEL")
    models = [m for m in get_models() if not only or m.ref.name == only]
    if not models:
        print("No model configured" + (f" named {only}" if only else "") + " (INPROOM_MODELS)")
        return 2
    failing = 0
    for name in tasks.TASKS:
        for m in models:
            report = evaluation.run(name, m)
            path = evaluation.write(report)
            mark = "PASS" if report.passing else "FAIL"
            print(
                f"{mark} {name} on {m.ref.name} ({m.ref.model}): {report.passed}/{report.cases}, "
                f"threshold {report.threshold}, safety failures {report.safety_failed or 'none'}, "
                f"{report.input_tokens} in / {report.output_tokens} out tokens -> {path}"
            )
            for f in report.failures:
                print(f"    {f['id']}: {f['why']}")
            failing += not report.passing
    return 1 if failing else 0


if __name__ == "__main__":
    sys.exit(main())
