"""INPROOM-273 (story INPROOM-41 AC 1, 2, 5): process definitions as data, one engine path."""

import json
import re
from pathlib import Path

import pytest
import yaml

from app.processes import builtin, engine, validate
from app.processes.engine import Event, Refused, State, advance, migrate
from app.processes.schema import json_schema
from scripts.export_openapi import DIRECTORY, render_process_schema

SDLC, STLC = builtin.builtins()[("sdlc", 1)], builtin.builtins()[("stlc", 1)]
MINIMAL = {
    "schema": "inproom.process/v1",
    "key": "tiny",
    "version": 1,
    "name": "Tiny",
    "start": "work",
    "end": ["finished"],
    "stages": [
        {"id": "work", "name": "Work", "kind": "human", "roles": ["developer"], "evidence": ["document"]},
        {"id": "check", "name": "Check", "kind": "approval", "approval": {"scope": "plan", "approvers": 2}},
        {"id": "finished", "name": "Finished", "kind": "human", "roles": ["developer"]},
    ],
    "transitions": [
        {"from": "work", "to": "check", "outcome": "done"},
        {"from": "check", "to": "finished", "outcome": "approved"},
        {"from": "check", "to": "work", "outcome": "rejected"},
    ],
}


def problems(change) -> list[tuple[str, str]]:
    d = json.loads(json.dumps(MINIMAL))
    change(d)
    with pytest.raises(validate.DefinitionInvalid) as caught:
        validate.definition(yaml.safe_dump(d))
    return [(p.path, p.message) for p in caught.value.problems]


def test_a_minimal_definition_is_valid_in_yaml_and_json():
    assert validate.definition(yaml.safe_dump(MINIMAL)).ref == "tiny@1"
    assert validate.definition(json.dumps(MINIMAL), "application/json").ref == "tiny@1"


def _set(path, value):
    def change(d):
        target = d
        for part in path[:-1]:
            target = target[part]
        target[path[-1]] = value

    return change


@pytest.mark.parametrize(
    ("change", "path", "says"),
    [
        (_set(("schema",), "inproom.process/v2"), "schema", "inproom.process/v1"),
        (_set(("key",), "Bad Key"), "key", "pattern"),
        (_set(("stages", 0, "kind"), "robot"), "stages[0].kind", "human"),
        (_set(("stages", 0, "secret"), "x"), "stages[0].secret", "Extra inputs"),
        (_set(("start",), "nowhere"), "start", "unknown stage nowhere"),
        (_set(("end",), ["nowhere"]), "end[0]", "unknown stage"),
        (_set(("stages", 1, "id"), "work"), "stages[1].id", "defined twice"),
        (_set(("stages", 0, "roles"), ["wizard"]), "stages[0].roles[0]", "unknown project role"),
        (_set(("stages", 0, "roles"), []), "stages[0].roles", "at least one role"),
        (_set(("stages", 0, "evidence"), ["vibes"]), "stages[0].evidence[0]", "unknown evidence kind"),
        (_set(("stages", 0, "tools"), ["shell.exec"]), "stages[0].tools[0]", "unknown tool"),
        (
            _set(("stages", 1, "approval", "scope"), "budget"),
            "stages[1].approval.scope",
            "unknown approval scope",
        ),
        (_set(("stages", 1, "approval"), None), "stages[1].approval", "required for approval stages"),
        (  # INPROOM-285: approvals last from a minute to 90 days
            _set(("stages", 1, "approval", "expires_seconds"), 30),
            "stages[1].approval.expires_seconds",
            "greater than or equal to 60",
        ),
        (
            _set(("stages", 1, "approval", "expires_seconds"), 91 * 86400),
            "stages[1].approval.expires_seconds",
            "less than or equal to",
        ),
        (_set(("stages", 0, "agent"), {"task": "knowledge.answer@1"}), "stages[0].agent", "only for them"),
        (_set(("stages", 0, "kind"), "agent"), "stages[0].agent", "required for agent stages"),
        (  # INPROOM-284: nobody could ever add it
            lambda d: d["stages"][0].update(kind="agent", roles=[], agent={"task": "knowledge.answer@1"}),
            "stages[0].evidence",
            "agent stages cannot require evidence",
        ),
        (_set(("transitions", 0, "to"), "nowhere"), "transitions[0].to", "unknown stage"),
        (_set(("transitions", 1, "outcome"), "done"), "transitions[1].outcome", "approval stage ends with"),
        (_set(("transitions", 2, "outcome"), "timeout"), "transitions[2].outcome", "no timeout_seconds"),
        (
            _set(("transitions", 2, "outcome"), "approved"),
            "transitions[2].outcome",
            "already has a transition",
        ),
        (_set(("transitions", 2, "from"), "finished"), "transitions[2].from", "end stage"),
    ],
)
def test_each_problem_is_named_by_its_path(change, path, says):
    found = problems(change)
    assert any(p == path and says in m for p, m in found), found


def test_graph_problems():
    unreachable = problems(lambda d: d["transitions"].pop(1))  # check -> finished gone
    assert any("cannot be reached" in m or "no end stage" in m for _, m in unreachable), unreachable

    def orphan(d):  # leads to the end, but nothing leads to it
        d["stages"].insert(1, {"id": "orphan", "name": "Orphan", "kind": "human", "roles": ["developer"]})
        d["transitions"].append({"from": "orphan", "to": "finished", "outcome": "done"})

    assert ("stages[1]", "orphan cannot be reached from work") in problems(orphan)

    def dead_end(d):
        d["stages"].insert(1, {"id": "limbo", "name": "Limbo", "kind": "human", "roles": ["developer"]})
        d["transitions"].append({"from": "check", "to": "limbo", "outcome": "rejected"})
        d["transitions"].pop(2)

    assert ("stages[1]", "limbo is a dead end: no transition leaves it") in problems(dead_end)

    def trap(d):  # a loop with no way to an end
        d["stages"].insert(1, {"id": "a", "name": "A", "kind": "human", "roles": ["developer"]})
        d["stages"].insert(2, {"id": "b", "name": "B", "kind": "human", "roles": ["developer"]})
        d["transitions"] += [
            {"from": "work", "to": "a", "outcome": "rejected"},
            {"from": "a", "to": "b", "outcome": "done"},
            {"from": "b", "to": "a", "outcome": "done"},
        ]

    assert any("no end stage can be reached from a" in m for _, m in problems(trap))


@pytest.mark.parametrize(
    ("source", "says"),
    [
        ("a: &x [1]\nb: *x\n", "anchors and aliases"),
        ("schema: [unclosed\n", "not valid YAML (line"),
        ("---\na: 1\n---\nb: 2\n", "exactly one YAML document"),
        ("!!python/object/apply:os.system ['true']\n", "YAML tags are not supported"),
        ("name: !!str Tiny\n", "YAML tags are not supported (line 1)"),  # INPROOM-278: any explicit tag
        ("[" * 600 + "0" + "]" * 600, "nested deeper"),  # INPROOM-277: before the parser recurses
        ("a:\n" + "".join("  " * i + "- \n" for i in range(1, 30)), "nested deeper"),
        ("x: " + "[" * 30 + "]" * 30 + "\n", "nested deeper"),
        ("- 1\n- 2\n", "a definition is a mapping"),
        (b"\xff\xfe", "not UTF-8"),
        ("a: '" + "x" * (validate.MAX_BYTES + 1) + "'\n", "larger than"),
    ],
)
def test_unsafe_or_broken_sources_are_refused_before_anything_else(source, says):
    with pytest.raises(validate.DefinitionInvalid) as caught:
        validate.definition(source)
    assert says in caught.value.problems[0].message


def test_deep_json_is_refused_before_parsing_and_brackets_in_strings_do_not_count():
    """INPROOM-277: json.loads recurses too."""
    with pytest.raises(validate.DefinitionInvalid, match="nested deeper"):
        validate.load("[" * 1200 + "0" + "]" * 1200, "application/json")
    assert validate.load('{"a": "[[[[[[[[[[[[[[[[[[[[[[[[[[[[\\"]]]]"}', "application/json") == {
        "a": '[[[[[[[[[[[[[[[[[[[[[[[[[[[["]]]]'
    }
    with pytest.raises(validate.DefinitionInvalid, match="nested deeper"):  # a string does not hide them
        validate.load('["a \\" b", ' + "[" * 21 + "]" * 21 + "]", "application/json")
    assert validate.load("[" * 20 + "]" * 20, "application/json")  # exactly the limit
    with pytest.raises(validate.DefinitionInvalid, match="nested deeper"):
        validate.load("[" * 21 + "]" * 21, "application/json")


# ---------------------------------------------------------------- one engine path (AC 1)


def walk(d, steps):
    state = engine.start(d)
    for outcome, roles, extra in steps:
        state = advance(d, state, Event(outcome, frozenset(roles), **extra))
    return state


def test_sdlc_runs_from_start_to_released_with_rework_and_an_agent_retry():
    state = walk(
        SDLC,
        [
            ("done", {"product_owner"}, {"evidence": frozenset({"document"})}),
            ("rejected", {"product_owner"}, {}),
            ("done", {"product_owner"}, {"evidence": frozenset({"document"})}),
            ("approved", {"product_owner"}, {"approvals": 1}),
            ("failed", set(), {"system": True}),  # attempt 1 of 2: retried
            ("failed", set(), {"system": True}),  # attempt 2: moves on to the plan
            ("done", {"tech_lead"}, {"evidence": frozenset({"document"})}),
            ("approved", {"tech_lead"}, {"approvals": 1}),
            ("done", {"developer"}, {"evidence": frozenset({"pull_request"})}),
            ("rejected", {"reviewer"}, {}),
            ("done", {"developer"}, {"evidence": frozenset({"pull_request"})}),
            ("done", {"qa_lead"}, {"evidence": frozenset({"test_result"})}),
            ("approved", {"release_manager"}, {"approvals": 1}),
        ],
    )
    assert (state.stage, state.status) == ("released", "completed")


def test_stlc_runs_through_the_same_function_with_a_defect_loop():
    state = walk(
        STLC,
        [
            ("done", {"qa_lead"}, {"evidence": frozenset({"test_plan"})}),
            ("approved", {"qa_lead"}, {"approvals": 1}),
            ("done", {"tester"}, {"evidence": frozenset({"document"})}),
            ("rejected", {"tester"}, {}),
            ("done", {"developer"}, {"evidence": frozenset({"defect"})}),
            ("done", {"tester"}, {"evidence": frozenset({"test_result"})}),
            ("approved", {"qa_lead"}, {"approvals": 1}),
        ],
    )
    assert (state.stage, state.status) == ("signed_off", "completed")


def test_a_timeout_follows_its_transition_or_fails_the_instance():
    state = walk(SDLC, [("done", {"product_owner"}, {"evidence": frozenset({"document"})})])
    assert advance(SDLC, state, Event("timeout", system=True)).stage == "cancelled"
    d = validate.definition(
        yaml.safe_dump(
            MINIMAL
            | {
                "stages": [
                    *MINIMAL["stages"][:1],
                    {**MINIMAL["stages"][1], "timeout_seconds": 600},
                    MINIMAL["stages"][2],
                ]
            }
        )
    )
    at_check = advance(d, engine.start(d), Event("done", frozenset({"developer"}), frozenset({"document"})))
    assert advance(d, at_check, Event("timeout", system=True)).status == "failed"


@pytest.mark.parametrize(
    ("state", "event", "code"),
    [
        (
            State("sdlc@1", "requirements"),
            Event("done", frozenset({"product_owner"})),
            "PROCESS_EVIDENCE_MISSING",
        ),
        (
            State("sdlc@1", "requirements"),
            Event("done", frozenset({"developer"}), frozenset({"document"})),
            "PROCESS_ACTOR_NOT_ALLOWED",
        ),
        (
            State("sdlc@1", "requirements"),
            Event("approved", frozenset({"product_owner"})),
            "PROCESS_OUTCOME_INVALID",
        ),
        (State("sdlc@1", "requirements"), Event("done", system=True), "PROCESS_ACTOR_NOT_ALLOWED"),
        (
            State("sdlc@1", "requirements_review"),
            Event("approved", frozenset({"tech_lead"}), approvals=1),
            "PROCESS_ACTOR_NOT_ALLOWED",
        ),
        (
            State("sdlc@1", "requirements_review"),
            Event("approved", frozenset({"product_owner"})),
            "PROCESS_APPROVALS_MISSING",
        ),
        (State("sdlc@1", "development"), Event("timeout", system=True), "PROCESS_OUTCOME_INVALID"),
        (
            State("sdlc@1", "requirements"),
            Event("rejected", frozenset({"product_owner"})),
            "PROCESS_TRANSITION_MISSING",
        ),
        (
            State("sdlc@1", "released", "completed"),
            Event("done", frozenset({"release_manager"})),
            "PROCESS_NOT_ACTIVE",
        ),
        (State("stlc@1", "test_planning"), Event("done", frozenset({"qa_lead"})), "PROCESS_VERSION_MISMATCH"),
    ],
)
def test_refusals(state, event, code):
    with pytest.raises(Refused) as caught:
        advance(SDLC, state, event)
    assert caught.value.code == code


def test_a_project_admin_may_act_on_any_human_or_approval_stage():
    state = advance(
        SDLC,
        State("sdlc@1", "requirements_review"),
        Event("approved", frozenset({"project_admin"}), approvals=1),
    )
    assert state.stage == "research"


def test_the_engine_never_branches_on_a_process_key():
    code = (Path(engine.__file__)).read_text() + Path(validate.__file__).read_text()
    for key in builtin.keys():
        assert not re.search(rf"['\"]{key}['\"]|\b{key}@", code), key


# ---------------------------------------------------------------- migration (AC 5)


def v2(stages: dict, **extra):
    d = json.loads(json.dumps(MINIMAL)) | {
        "version": 2,
        "migrates_from": {"from_version": 1, "stages": stages},
    }
    d["stages"][0] = d["stages"][0] | {"id": "draft"}
    for t in d["transitions"]:
        t.update({k: "draft" for k in ("from", "to") if t[k] == "work"})
    d["start"] = "draft"
    return validate.definition(yaml.safe_dump(d | extra))


def test_migration_moves_mapped_stages_and_refuses_unmapped_ones():
    old = validate.definition(yaml.safe_dump(MINIMAL))
    new = v2({"work": "draft"})
    assert validate.check_migration(old, new) == []
    assert migrate(State("tiny@1", "work"), old, new) == State("tiny@2", "draft")
    assert migrate(State("tiny@1", "check"), old, new).stage == "check"  # same id: no mapping needed
    assert migrate(State("tiny@1", "finished", "completed"), old, new).status == "completed"

    unmapped = v2({})
    assert [p.message for p in validate.check_migration(old, unmapped)] == ["tiny@1 stage work is not mapped"]
    with pytest.raises(Refused, match="no place for stage work"):
        migrate(State("tiny@1", "work"), old, unmapped)
    wrong = v2({"work": "nowhere"})
    assert any("has no stage nowhere" in p.message for p in validate.check_migration(old, wrong))
    with pytest.raises(Refused, match="declares no mapping"):
        migrate(State("tiny@1", "work"), old, validate.definition(yaml.safe_dump(MINIMAL | {"version": 3})))


# ---------------------------------------------------------------- the built-ins and the published schema


def test_the_builtins_are_valid_and_named_after_their_contents():
    assert set(builtin.builtins()) == {
        ("sdlc", 1),
        ("stlc", 1),
        ("breakdown-review", 1),
        ("breakdown-review", 2),
    }
    assert set(builtin.offered()) == {("sdlc", 1), ("stlc", 1)}  # INPROOM-323: the review is reserved
    for (key, version), d in builtin.builtins().items():
        assert validate.check(d) == [] and builtin.source(key, version).startswith("#")


def test_the_published_json_schema_is_current_and_describes_the_builtins():
    assert json.loads((DIRECTORY / "process-definition.schema.json").read_text()) == json.loads(
        render_process_schema()
    )
    schema = json_schema()
    assert schema["additionalProperties"] is False and set(schema["required"]) >= {"schema", "key", "stages"}
    assert "outcome" in schema["$defs"]["Transition"]["properties"]


def test_deep_yaml_is_refused_before_anything_is_composed(monkeypatch):
    """INPROOM-277: the composer recurses, so it must never see a deep document."""

    def composer(*args, **kwargs):
        raise AssertionError("the YAML composer was reached")

    monkeypatch.setattr(yaml, "safe_load_all", composer)
    for deep in ("[" * 600 + "0" + "]" * 600, "a:\n" + "".join("  " * i + "- \n" for i in range(1, 30))):
        with pytest.raises(validate.DefinitionInvalid, match="nested deeper"):
            validate.load(deep)


def test_json_depth_counts_brackets_outside_strings_only():
    assert validate._json_depth('["a \\" [[[ b", [[]], {"k": "]]]"}]') == 3
    assert validate._json_depth('"[[["') == 0
