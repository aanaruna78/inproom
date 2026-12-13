"""Request bodies for the process instance routes in the security suites (INPROOM-281).

The stage routes send a stale `expected_entry`: an allowed caller reaches a business rule (409) before any
stage role check, so the suites test project access, and the stage rules are tested in
tests/test_process_instances_api_integration.py."""

import uuid

STALE = 999


def instance_body(method: str, path: str) -> dict | None:
    """The JSON body for a process instance route, or None for any other route."""
    if method != "POST" or "/process-instances" not in path:
        return None
    if path.endswith("/process-instances"):
        return {"process": "stlc", "title": "security suite"}
    if path.endswith("/migrate"):
        return {"process": "stlc", "all": True}
    if path.endswith("/evidence"):
        return {"kind": "document", "ref": "x", "expected_entry": STALE}
    if path.endswith("/events"):
        return {"outcome": "done", "expected_entry": STALE}
    if path.endswith("/proposals"):  # INPROOM-285
        return {"summary": "security suite", "body": {}, "expected_entry": STALE}
    if path.endswith("/votes"):
        return {
            "decision": "approve",
            "expected_entry": STALE,
            "proposal_version": 1,
            "proposal_sha256": "0" * 64,
        }
    if "/tools/" in path:  # INPROOM-292
        return {"expected_entry": STALE, "input": {}}
    if path.endswith("/settle"):
        return {"decision": "fail", "reason": "security suite"}
    return {"reason": "security suite"}  # hold, resume, cancel


def start(client, project_id: str, headers: dict) -> str:
    """Start an STLC instance (no agent stage, no inputs) for the suites' worlds."""
    r = client.post(
        f"/v1/projects/{project_id}/process-instances",
        json={"process": "stlc", "title": "world"},
        headers=headers | {"Idempotency-Key": uuid.uuid4().hex},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]
