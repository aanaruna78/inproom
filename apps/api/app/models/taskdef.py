"""What a model task is (INPROOM-255), apart from the task list, so task modules elsewhere (the breakdown
tasks, INPROOM-314) can define theirs without importing the list."""

import hashlib
import json
from dataclasses import dataclass

from pydantic import BaseModel


def prompt_hash(system: str, output: type[BaseModel]) -> str:
    raw = json.dumps([system, output.model_json_schema()], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True)
class Task:
    name: str  # includes the version: a change of meaning is a new name
    prompt_version: str  # changes with any word of the prompt
    description: str
    timeout_seconds: float  # of all model attempts together; below the idempotency lease (120 s)
    max_output_tokens: int
    requires: tuple[str, ...]
    prompt_sha256: str  # of the prompt and the output type: any change of either changes it (INPROOM-255)
