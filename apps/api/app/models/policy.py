"""The one rule: may a project use this model, or the embedder (INPROOM-250 / story INPROOM-39)?

Policy and regions must both allow it. `local_only` needs a `local` location. A project with regions needs a
region label that is in its list: no label means refused. An unknown policy allows nothing.
"""

from dataclasses import dataclass
from typing import Literal

Why = Literal["policy", "region"]
REGION = r"^[a-z0-9][a-z0-9-]{0,29}$"


@dataclass(frozen=True)
class Effective:
    """What applies to a project, after the tenant's default."""

    policy: str
    regions: tuple[str, ...] = ()  # empty: no restriction


def refusal(effective: Effective | str, location: str, region: str | None) -> Why | None:
    """Why it may not be used, or None when it may."""
    e = Effective(effective) if isinstance(effective, str) else effective
    by_policy = {"local_only": location == "local", "cloud_allowed": True, "tenant_default": True}
    if not by_policy.get(e.policy, False):
        return "policy"
    if e.regions and region not in e.regions:
        return "region"
    return None
