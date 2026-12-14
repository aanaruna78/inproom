"""The built-in process packages (INPROOM-273): apps/api/processes/<key>@<version>.yaml, read-only.

Loaded and fully validated on first use; a broken built-in fails loudly, it is never skipped. Tenant keys may
not reuse a built-in key (INPROOM-274).
"""

from functools import lru_cache
from pathlib import Path

from app.processes import validate
from app.processes.schema import Definition

DIRECTORY = Path(__file__).resolve().parents[2] / "processes"
# Built-ins a feature drives itself (INPROOM-323: the breakdown review). They are found like any built-in, so
# their instances run, but they are not offered: never listed, pinned or started through the process routes.
RESERVED = frozenset({"breakdown-review"})


@lru_cache
def builtins() -> dict[tuple[str, int], Definition]:
    out: dict[tuple[str, int], Definition] = {}
    for path in sorted(DIRECTORY.glob("*.yaml")):
        d = validate.definition(path.read_bytes())
        if path.stem != d.ref:
            raise ValueError(f"{path.name} holds {d.ref}: the file name must be <key>@<version>.yaml")
        out[(d.key, d.version)] = d
    return out


def source(key: str, version: int) -> str:
    return (DIRECTORY / f"{key}@{version}.yaml").read_text()


def keys() -> frozenset[str]:
    return frozenset(k for k, _ in builtins())


def offered() -> dict[tuple[str, int], Definition]:
    """The built-ins projects may list, pin and start."""
    return {k: d for k, d in builtins().items() if k[0] not in RESERVED}
