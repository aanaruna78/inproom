"""The selection of related tests (scripts/affected_tests.py)."""

from pathlib import Path

from scripts import affected_tests as at

TESTS = {str(p.relative_to(at.API)): p.read_text() for p in (at.API / "tests").rglob("test_*.py")}


def pick(*paths):
    return at.select(list(paths), TESTS)


def test_the_selection():
    smoke = pick()
    assert len(smoke) == len(at.SMOKE) and pick("app/modules/nothing.md") == smoke
    graph = pick("app/modules/graph.py")
    assert "tests/test_graph_integration.py" in graph and "tests/test_kms.py" not in graph
    assert len(graph) < len(TESTS) / 3
    assert "tests/security/test_model_key_security.py" in pick("app/modules/model_broker.py")  # by area
    assert "tests/test_secret_envelopes_integration.py" in pick("app/connectors/vault.py")  # by import
    assert "tests/test_kms.py" in pick("tests/fakes/vault.py")  # a changed fake
    assert set(pick("tests/test_graph_unit.py")) == {*smoke, "tests/test_graph_unit.py"}
    assert set(at.WIDER) <= set(pick("app/db.py"))


def test_every_name_in_the_selection_exists():
    for name in (*at.SMOKE, *at.WIDER):
        path, _, test = name.partition("::")
        assert path in TESTS and f"def {test}" in TESTS[path], name
    for globs in at.AREAS.values():
        for g in globs:
            assert any(Path(t).match(f"tests/{g}.py") for t in TESTS), g
