"""Approvals through the API (INPROOM-43): a proposal is submitted, and votes name its version and hash."""

import uuid


def proposed(client, instance_url: str, entry: int, headers: dict, summary: str = "the work") -> dict:
    """Submit a proposal to the approval stage at `entry` as `headers`; returns what a vote names."""
    r = client.post(
        f"{instance_url}/proposals",
        json={"summary": summary, "body": {"summary": summary}, "expected_entry": entry},
        headers=headers | {"Idempotency-Key": uuid.uuid4().hex},
    )
    assert r.status_code in (200, 201), r.text
    return {"proposal_version": r.json()["version"], "proposal_sha256": r.json()["sha256"]}
