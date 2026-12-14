"""The generated work item contract (INPROOM-313 / story INPROOM-47).

A node's `fields` hold everything but its title. Each list entry is an `Item`: its text, the baseline
requirement numbers it rests on (`cites`), and whether it is an assumption (nothing cites it). A human edit
writes items without citations; generation (INPROOM-314) fills both. `jira_fields` holds values for fields the
target Jira project requires on create beyond the ones the publisher fills itself.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

KINDS = ("epic", "story", "subtask")
CHILD_OF = {"epic": None, "story": "epic", "subtask": "story"}  # the kind a parent must have
MAX_ITEMS = 50
MAX_ITEM = 2000


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: Annotated[str, Field(min_length=1, max_length=MAX_ITEM)]
    cites: Annotated[list[int], Field(max_length=20)] = []
    assumption: bool = False


Items = Annotated[list[Item], Field(max_length=MAX_ITEMS)]


class Tests(BaseModel):
    model_config = ConfigDict(extra="forbid")
    positive: Items = []
    negative: Items = []
    boundary: Items = []
    security: Items = []
    integration: Items = []
    regression: Items = []


class NodeFields(BaseModel):
    """Every field is optional: a one-line Epic is a valid draft. Lists keep their order."""

    model_config = ConfigDict(extra="forbid")
    description: Annotated[str, Field(max_length=20_000)] | None = None
    user_problem: Annotated[str, Field(max_length=4000)] | None = None
    goal: Annotated[str, Field(max_length=4000)] | None = None  # epics
    scope: Items | None = None
    non_goals: Items | None = None
    dependencies: Items | None = None
    risks: Items | None = None  # epics
    implementation_plan: Items | None = None
    interfaces: Items | None = None  # API, data and UI impacts
    expected_results: Items | None = None
    acceptance_criteria: Items | None = None
    tests: Tests | None = None
    done_criteria: Items | None = None  # subtasks
    evidence_needed: Items | None = None
    open_questions: Items | None = None
    assumptions: Items | None = None
    confidence: Literal["high", "medium", "low"] | None = None
    jira_fields: Annotated[dict[str, Annotated[str, Field(max_length=2000)]], Field(max_length=30)] | None = (
        None
    )


FIELD_NAMES = tuple(NodeFields.model_fields)
