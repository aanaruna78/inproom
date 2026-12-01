"""The test files related to a change: `python scripts/affected_tests.py [BASE]` (default: origin/main).

Prints pytest arguments, one per line. A test file is related when it changed, imports a changed module, or
belongs to its area (AREAS). Shared plumbing (PLUMBING) selects a wider set. SMOKE always runs. What this
misses, the daily run of everything finds (`make test`, `make test-full`, `make e2e`).
"""

import re
import subprocess
import sys
from pathlib import Path

API = Path(__file__).resolve().parents[1]
SMOKE = [
    "tests/test_contracts.py",
    "tests/test_health.py",
    "tests/test_rls_integration.py",
    "tests/test_source_health_integration.py::test_every_emitted_error_code_is_explained",
    "tests/security/test_rbac_matrix.py::test_every_route_has_an_rbac_rule",
]
PLUMBING = (
    r"app/(db|db_schema|main|auth|idempotency|errors|api_errors|config|audit)\.py|app/authz/|tests/conftest"
)
WIDER = [
    "tests/test_plumbing_integration.py",
    "tests/test_authz_integration.py",
    "tests/test_workspaces_projects_integration.py",
    "tests/test_connections_integration.py",
    "tests/test_settings_integration.py",
    "tests/test_sync_worker_integration.py",
    "tests/test_model_api_integration.py",
]
AREAS = {  # changed path -> test files (globs under tests/)
    r"app/models/|modules/model": ["test_model_*", "security/test_model_key*"],
    r"connectors/(kms|keyring|vault)|rewrap": [
        "test_kms*",
        "test_vault*",
        "test_secret_*",
        "test_model_keys*",
    ],
    r"connectors/|modules/(connection|sources)": [
        "test_connect*",
        "test_reauth*",
        "test_egress*",
        "*adapter*",
    ],
    r"jira": ["test_jira_*", "test_reconcile_jira*"],
    r"confluence": ["test_confluence_*"],
    r"webhooks": ["test_*webhooks*"],
    r"app/sync/|sync_status": ["test_sync_*", "test_reconcile_*", "test_source_health*", "test_consistent*"],
    r"connection_health": ["test_source_health*", "test_consistent*", "test_reauth*"],
    r"content/(embed|embeddings|retrieval)|modules/knowledge": [
        "test_embed*",
        "test_knowledge_*",
        "test_retriev*",
    ],
    r"content/(ingest|store|retention|visibility)|modules/content": ["test_content_*", "test_documents_*"],
    r"content/(chunking|parsing|producers|derivatives)": ["test_content_*", "test_chunking*", "test_parser*"],
    r"content/code|modules/code": ["test_code_*"],
    r"graph": ["test_graph_*"],
    r"memory": ["test_memory_*"],
    r"provenance|source_policy": ["test_provenance_*", "test_source_policies*"],
    r"migration": ["test_migration_*"],
    r"modules/(settings|members|projects|workspaces)": [
        "test_settings_*",
        "test_members_*",
        "test_workspaces_*",
    ],
    r"authz/": ["test_authz_*"],
}


def changed(base: str) -> list[str]:
    root = API.parents[1]
    tracked = subprocess.run(
        ["git", "diff", "--name-only", base], cwd=root, capture_output=True, text=True, check=True
    ).stdout
    new = subprocess.run(
        ["git", "ls-files", "-o", "--exclude-standard"], cwd=root, capture_output=True, text=True, check=True
    ).stdout
    return sorted({p.removeprefix("apps/api/") for p in (tracked + new).split() if p.startswith("apps/api/")})


def select(paths: list[str], tests: dict[str, str]) -> list[str]:
    """`tests`: path -> source of every test file."""
    out: set[str] = set()
    for path in paths:
        if path in tests:
            out.add(path)
        if path.startswith("app/") and path.endswith(".py"):
            parts = path.removesuffix(".py").split("/")
            module, package, stem = ".".join(parts), ".".join(parts[:-1]), parts[-1]
            uses = re.compile(rf"\b{re.escape(module)}\b|from {re.escape(package)} import [^\n]*\b{stem}\b")
            broad = re.search(PLUMBING, path)  # nearly every test imports these: WIDER stands in for them
            out |= {t for t, source in tests.items() if not broad and uses.search(source)}
        elif path.startswith("tests/") and path.endswith(".py") and path not in tests:  # a fake or a helper
            stem = Path(path).stem
            out |= {t for t, source in tests.items() if re.search(rf"\btests\.(fakes\.)?{stem}\b", source)}
        for pattern, globs in AREAS.items():
            if not path.startswith("tests/") and re.search(pattern, path):
                out |= {t for t in tests for g in globs if Path(t).match(f"tests/{g}.py")}
        if re.search(PLUMBING, path):
            out |= set(WIDER)
    named = {s.split("::")[0] for s in SMOKE if "::" not in s} | out
    return sorted(named) + [s for s in SMOKE if "::" in s and s.split("::")[0] not in named]


def main() -> int:
    base = sys.argv[1] if len(sys.argv) > 1 else "origin/main"
    tests = {str(p.relative_to(API)): p.read_text() for p in (API / "tests").rglob("test_*.py")}
    try:
        paths = changed(base)
    except subprocess.CalledProcessError:
        print(f"affected_tests: cannot compare with {base!r}: smoke set only", file=sys.stderr)
        paths = []
    chosen = select(paths, tests)
    print(
        f"affected_tests: {len(paths)} changed files, {len(chosen)} of {len(tests)} test files",
        file=sys.stderr,
    )
    print("\n".join(chosen))
    return 0


if __name__ == "__main__":
    sys.exit(main())
