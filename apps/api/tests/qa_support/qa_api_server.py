"""QA-only FastAPI process with public test JWKS; uses the unmodified application."""

import json
import os
from dataclasses import replace

from app.auth import JwksCache, get_jwks_cache
from app.main import create_app
from app.models import tasks

if "QA_TASK_SECONDS" in os.environ:
    task = replace(tasks.KNOWLEDGE_ANSWER, timeout_seconds=float(os.environ["QA_TASK_SECONDS"]))
    tasks.TASKS[task.name] = task

app = create_app()
app.dependency_overrides[get_jwks_cache] = lambda: JwksCache(lambda: json.loads(os.environ["QA_PUBLIC_JWKS"]))
