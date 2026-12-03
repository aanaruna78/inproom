"""Write the API's contracts to packages/contracts, or verify they are current (--check):
- openapi.json, the HTTP API;
- process-definition.schema.json, the JSON Schema of process definitions (INPROOM-273)."""

import json
import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.main import create_app  # noqa: E402
from app.processes.schema import json_schema  # noqa: E402

DIRECTORY = Path(__file__).resolve().parents[3] / "packages" / "contracts"
CONTRACT = DIRECTORY / "openapi.json"


def render() -> str:
    return json.dumps(create_app().openapi(), indent=2, sort_keys=True) + "\n"


def render_process_schema() -> str:
    return json.dumps(json_schema(), indent=2, sort_keys=True) + "\n"


CONTRACTS: dict[str, Callable[[], str]] = {
    "openapi.json": render,
    "process-definition.schema.json": render_process_schema,
}


def main() -> int:
    stale = []
    for name, make in CONTRACTS.items():
        path, current = DIRECTORY / name, make()
        if "--check" in sys.argv:
            if (path.read_text() if path.exists() else "") != current:
                stale.append(name)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(current)
        print(f"contracts: wrote {path}")
    if stale:
        print(
            f"CONTRACT DRIFT: {', '.join(stale)} in packages/contracts is out of date.\n"
            "Run `make contracts` and commit the result.",
            file=sys.stderr,
        )
        return 1
    if "--check" in sys.argv:
        print("contracts: " + ", ".join(CONTRACTS) + " are up to date")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
