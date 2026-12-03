"""Names a process definition may use (INPROOM-273): evidence kinds and tools.

Roles and approval scopes come from the authorization policy, agent tasks from the task registry. Tools are
only names here; INPROOM-44 enforces the allowlists. A new tool or evidence kind is added here, with a test.
"""

EVIDENCE: frozenset[str] = frozenset(
    {
        "document",
        "jira_issue",
        "confluence_page",
        "pull_request",
        "commit",
        "build",
        "test_plan",
        "test_result",
        "defect",
        "release_note",
    }
)

TOOLS: frozenset[str] = frozenset(
    {
        "knowledge.search",
        "knowledge.retrieve",
        "jira.read",
        "jira.write",
        "confluence.read",
        "confluence.write",
        "git.read",
        "git.pr.comment",
        "ci.read",
        "test.run",
    }
)
