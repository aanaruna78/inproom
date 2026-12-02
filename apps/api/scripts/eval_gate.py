"""CI: fail when a task's prompt changed without a passing evaluation report (INPROOM-257)."""

import sys

from app.models import evaluation


def main() -> int:
    problems = evaluation.gate_problems()
    for p in problems:
        print(f"evaluation gate: {p}")
    if not problems:
        print("evaluation gate: every task's prompt is the locked baseline or has a passing report")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
