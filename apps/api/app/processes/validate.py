"""Reading and checking process definitions (INPROOM-273 / story INPROOM-41).

`parse(source, media_type)` reads YAML or JSON safely; `check(definition)` finds what the structure cannot
say; `check_migration(old, new)` checks a stage mapping. Every problem names its path, for example
`stages[3].approval.scope`, so an author can fix all of them at once. Pure: no I/O.

YAML is read with the safe loader only, after its event stream has been checked: no anchors or aliases
(they can expand a small file into a huge one), no explicit tags, at most MAX_DEPTH levels of nesting. JSON
nesting is checked before parsing too: both parsers recurse, so a small deep file must never reach them
(INPROOM-277).
"""

import json
from collections import deque
from dataclasses import dataclass
from typing import Any

import yaml
from pydantic import ValidationError

from app.authz.policy import APPROVER_SCOPES, PROJECT_ROLES
from app.processes import catalog
from app.processes.schema import OUTCOMES, Definition

MAX_BYTES, MAX_DEPTH = 256 * 1024, 20


@dataclass(frozen=True)
class Problem:
    path: str
    message: str


class DefinitionInvalid(Exception):  # noqa: N818 - the API error's name
    def __init__(self, problems: list[Problem]):
        super().__init__("; ".join(f"{p.path}: {p.message}" for p in problems[:5]))
        self.problems = problems


def _path(loc: tuple[Any, ...]) -> str:
    out = ""
    for part in loc:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out += ("." if out else "") + str(part)
    return out or "$"


def _depth(value: Any, level: int = 1) -> int:
    if isinstance(value, dict):
        return max([level, *(_depth(v, level + 1) for v in value.values())])
    if isinstance(value, list):
        return max([level, *(_depth(v, level + 1) for v in value)])
    return level


def _check_yaml_events(text: str, deep: DefinitionInvalid) -> None:
    """Walk the event stream, which the parser produces without recursion: refuse anchors, aliases and any
    explicit tag (INPROOM-278), and nesting deeper than MAX_DEPTH, before anything is composed."""
    depth = 0
    for event in yaml.parse(text, Loader=yaml.SafeLoader):
        if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None):
            raise DefinitionInvalid([Problem("$", "YAML anchors and aliases are not supported")])
        if getattr(event, "tag", None) is not None:
            line = event.start_mark.line + 1 if event.start_mark else "?"
            raise DefinitionInvalid([Problem("$", f"YAML tags are not supported (line {line})")])
        if isinstance(event, yaml.CollectionStartEvent):
            depth += 1
            if depth > MAX_DEPTH:
                raise deep
        elif isinstance(event, yaml.CollectionEndEvent):
            depth -= 1


def _json_depth(text: str) -> int:
    """The deepest bracket nesting of a JSON text, outside strings; without recursion."""
    depth = deepest = 0
    in_string = escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
            deepest = max(deepest, depth)
        elif ch in "]}":
            depth -= 1
    return deepest


def load(source: str | bytes, media_type: str = "application/yaml") -> Any:
    """The parsed document, or DefinitionInvalid. JSON when the media type says so, YAML otherwise."""
    raw = source.encode() if isinstance(source, str) else source
    if len(raw) > MAX_BYTES:
        raise DefinitionInvalid([Problem("$", f"larger than {MAX_BYTES // 1024} KB")])
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise DefinitionInvalid([Problem("$", "not UTF-8 text")]) from None
    deep = DefinitionInvalid([Problem("$", f"nested deeper than {MAX_DEPTH} levels")])
    try:
        if "json" in media_type:
            if _json_depth(text) > MAX_DEPTH:  # before parsing: the parser recurses (INPROOM-277)
                raise deep
            value = json.loads(text)
        else:
            _check_yaml_events(text, deep)  # before composing: the composer recurses (INPROOM-277)
            documents = list(yaml.safe_load_all(text))
            if len(documents) != 1:
                raise DefinitionInvalid([Problem("$", "exactly one YAML document is expected")])
            value = documents[0]
    except (yaml.YAMLError, json.JSONDecodeError) as exc:
        where = getattr(exc, "problem_mark", None) or getattr(exc, "lineno", None)
        line = f" (line {where.line + 1})" if hasattr(where, "line") else f" (line {where})" if where else ""
        raise DefinitionInvalid(
            [Problem("$", f"not valid {'JSON' if 'json' in media_type else 'YAML'}{line}")]
        ) from None
    except RecursionError:  # a last line of defence: never a server error
        raise deep from None
    if _depth(value) > MAX_DEPTH:
        raise DefinitionInvalid([Problem("$", f"nested deeper than {MAX_DEPTH} levels")])
    return value


def structure(value: Any) -> Definition:
    """The definition, or DefinitionInvalid listing every structural problem."""
    if not isinstance(value, dict):
        raise DefinitionInvalid([Problem("$", "a definition is a mapping")])
    try:
        return Definition.model_validate(value)
    except ValidationError as exc:
        problems = [
            Problem(_path(e["loc"]), e["msg"]) for e in exc.errors(include_input=False, include_url=False)
        ]
        raise DefinitionInvalid(problems) from None


def check(d: Definition, tasks: frozenset[str] | None = None) -> list[Problem]:
    """What the structure cannot say: references, kinds and outcomes, reachability, dead ends."""
    from app.models.tasks import INPUTS  # noqa: PLC0415 - the task registry imports the model stack

    known_tasks = tasks if tasks is not None else frozenset(INPUTS)  # INPROOM-306: only tasks with inputs
    problems: list[Problem] = []
    add = problems.append
    index: dict[str, int] = {}
    for i, s in enumerate(d.stages):
        at = f"stages[{i}]"
        if s.id in index:
            add(Problem(f"{at}.id", f"stage {s.id} is defined twice"))
        index.setdefault(s.id, i)
        for j, role in enumerate(s.roles):
            if role not in PROJECT_ROLES:
                add(Problem(f"{at}.roles[{j}]", f"unknown project role {role}"))
        for j, kind in enumerate(s.evidence):
            if kind not in catalog.EVIDENCE:
                add(Problem(f"{at}.evidence[{j}]", f"unknown evidence kind {kind}"))
        for j, tool in enumerate(s.tools):
            if tool not in catalog.TOOLS:
                add(Problem(f"{at}.tools[{j}]", f"unknown tool {tool}"))
        if s.kind == "agent" and s.evidence:  # INPROOM-284: nobody works an agent stage, so none could add it
            add(Problem(f"{at}.evidence", "agent stages cannot require evidence"))
        if (s.kind == "agent") != (s.agent is not None):
            add(Problem(f"{at}.agent", "required for agent stages, and only for them"))
        if (s.kind == "approval") != (s.approval is not None):
            add(Problem(f"{at}.approval", "required for approval stages, and only for them"))
        if s.agent and s.agent.task not in known_tasks:
            add(Problem(f"{at}.agent.task", f"unknown agent task {s.agent.task}"))
        if s.approval and s.approval.scope not in APPROVER_SCOPES:
            add(Problem(f"{at}.approval.scope", f"unknown approval scope {s.approval.scope}"))
        if s.kind == "human" and not s.roles:
            add(Problem(f"{at}.roles", "a human stage needs at least one role"))
    if d.start not in index:
        add(Problem("start", f"unknown stage {d.start}"))
    for j, e in enumerate(d.end):
        if e not in index:
            add(Problem(f"end[{j}]", f"unknown stage {e}"))
    if d.start in d.end:
        add(Problem("start", "the start stage cannot be an end stage"))

    exits: dict[str, set[str]] = {sid: set() for sid in index}
    seen: set[tuple[str, str]] = set()
    for j, t in enumerate(d.transitions):
        at = f"transitions[{j}]"
        if t.from_ not in index:
            add(Problem(f"{at}.from", f"unknown stage {t.from_}"))
            continue
        if t.to not in index:
            add(Problem(f"{at}.to", f"unknown stage {t.to}"))
            continue
        stage = d.stages[index[t.from_]]
        if t.from_ in d.end:
            add(Problem(f"{at}.from", f"{t.from_} is an end stage: nothing leaves it"))
        if t.outcome not in OUTCOMES[stage.kind]:
            allowed = ", ".join(sorted(OUTCOMES[stage.kind]))
            add(Problem(f"{at}.outcome", f"a {stage.kind} stage ends with {allowed}, not {t.outcome}"))
        if t.outcome == "timeout" and stage.timeout_seconds is None:
            add(Problem(f"{at}.outcome", f"{t.from_} has no timeout_seconds"))
        if (t.from_, t.outcome) in seen:
            add(Problem(f"{at}.outcome", f"{t.from_} already has a transition on {t.outcome}"))
        seen.add((t.from_, t.outcome))
        exits[t.from_].add(t.to)

    if problems:
        return problems  # reachability on a broken graph only repeats the same problems
    forward = _reach({d.start}, exits)
    backward = _reach(set(d.end), {s: {f for f, tos in exits.items() if s in tos} for s in index})
    for sid, i in index.items():
        if sid not in forward:
            add(Problem(f"stages[{i}]", f"{sid} cannot be reached from {d.start}"))
        elif sid not in d.end and not exits[sid]:
            add(Problem(f"stages[{i}]", f"{sid} is a dead end: no transition leaves it"))
        elif sid not in backward:
            add(Problem(f"stages[{i}]", f"no end stage can be reached from {sid}"))
        elif sid not in d.end and not any(
            t.from_ == sid and t.outcome in ("done", "approved") for t in d.transitions
        ):
            add(Problem(f"stages[{i}]", f"{sid} has no transition on done or approved"))
    return problems


def _reach(start: set[str], edges: dict[str, set[str]]) -> set[str]:
    seen, todo = set(start), deque(start)
    while todo:
        for nxt in edges.get(todo.popleft(), ()):
            if nxt not in seen:
                seen.add(nxt)
                todo.append(nxt)
    return seen


def check_migration(old: Definition, new: Definition) -> list[Problem]:
    """Whether `new` declares how every stage of `old` moves (its `migrates_from`)."""
    m = new.migrates_from
    if m is None or m.from_version != old.version or new.key != old.key:
        return [Problem("migrates_from", f"no stage mapping from {old.ref}")]
    problems = []
    for old_id, new_id in m.stages.items():
        if old.stage(old_id) is None:
            problems.append(Problem(f"migrates_from.stages.{old_id}", f"{old.ref} has no stage {old_id}"))
        if new.stage(new_id) is None:
            problems.append(Problem(f"migrates_from.stages.{old_id}", f"{new.ref} has no stage {new_id}"))
    for s in old.stages:
        if s.id not in m.stages and new.stage(s.id) is None:
            problems.append(Problem("migrates_from.stages", f"{old.ref} stage {s.id} is not mapped"))
    return problems


def definition(source: str | bytes, media_type: str = "application/yaml") -> Definition:
    """Parse, check the structure and the meaning; DefinitionInvalid with every problem found."""
    d = structure(load(source, media_type))
    if problems := check(d):
        raise DefinitionInvalid(problems)
    return d
