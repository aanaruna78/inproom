"""INPROOM-285 (story INPROOM-43): the proposal hash covers exactly its content, in a stable form."""

from app.processes import proposals

A = {
    "object_id": "00000000-0000-0000-0000-00000000000a",
    "revision_id": "00000000-0000-0000-0000-0000000000a1",
}
B = {
    "object_id": "00000000-0000-0000-0000-00000000000b",
    "revision_id": "00000000-0000-0000-0000-0000000000b1",
}


def test_the_hash_ignores_key_and_source_order():
    one = proposals.digest("s", {"x": 1, "y": [1, 2]}, {"jira": "P"}, [A, B])
    assert one == proposals.digest("s", {"y": [1, 2], "x": 1}, {"jira": "P"}, [B, A])
    assert len(one) == 64 and int(one, 16) >= 0


def test_the_hash_changes_with_every_part_of_the_content():
    base = proposals.digest("s", {"x": 1}, None, [A])
    changed = [
        proposals.digest("t", {"x": 1}, None, [A]),
        proposals.digest("s", {"x": 2}, None, [A]),
        proposals.digest("s", {"x": 1}, {"jira": "P"}, [A]),
        proposals.digest("s", {"x": 1}, None, [A, B]),
        proposals.digest("s", {"x": 1}, None, [A | {"revision_id": B["revision_id"]}]),  # another revision
        proposals.digest("s", {"x": [1]}, None, [A]),
    ]
    assert base not in changed and len(set(changed)) == len(changed)


def test_a_stored_proposal_is_intact_only_while_it_hashes_to_its_record():
    p = {"summary": "s", "body": {"x": 1}, "target": None, "sources": [A]}
    p["sha256"] = proposals.digest(**{k: p[k] for k in ("summary", "body", "target", "sources")})
    assert proposals.intact(p)
    assert not proposals.intact(p | {"body": {"x": 2}})
