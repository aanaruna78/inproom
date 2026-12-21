"""Plain-language explanations for connector and sync error codes (INPROOM-145 / story INPROOM-26).

APIs keep returning the stable `code`; screens and the attention/status APIs add `title`, `explanation` and
`action` from here. A unit test asserts that every code the connectors and the sync worker can emit is here.
"""

from typing import Any

CATALOG: dict[str, tuple[str, str, str]] = {
    # code: (title, what happened, what to do)
    # ---- breakdown checks and write-plan blockers (INPROOM-313)
    "NO_TARGET": (
        "No Jira target",
        "The breakdown tree has no Jira project to be published to.",
        "Link a Jira project to this project, then choose it as the tree's target.",
    ),
    "NO_JIRA_SCHEMA": (
        "Not checked against Jira",
        "Without a target Jira project, nodes are checked against the default hierarchy only.",
        "Choose the tree's target Jira project.",
    ),
    "SCHEMA_UNAVAILABLE": (
        "Jira schema unknown",
        "The target Jira project's schema was never discovered.",
        "Discover the Jira source's schema again.",
    ),
    "SCHEMA_CHANGED": (
        "Jira schema changed",
        "The target Jira project's schema changed since the tree was last checked.",
        "Review the nodes' checks, then confirm the target again.",
    ),
    "SOURCE_PAUSED": (
        "Jira source paused",
        "The target Jira source is paused, so nothing can be published through it.",
        "Resolve the pause on the sources page.",
    ),
    "PROJECT_READ_ONLY": (
        "Jira is read-only here",
        "The project's settings do not allow writes to Jira.",
        "A project admin can change the write mode in the project settings.",
    ),
    "NO_WRITE_PERMISSION": (
        "Cannot create Jira issues",
        "The Jira credential lacks the permission to create issues in the target project.",
        "Grant the credential Create Issues in Jira, then discover the schema again.",
    ),
    # INPROOM-315: MIGRATION matching
    "MATCH_REQUIRED": (
        "Not matched with Jira",
        "This Epic or Story has not been matched against the existing Jira issues, or matching could not be "
        "trusted (stale inventory, paused source).",
        "Fix what the plan reports, then run matching again.",
    ),
    "MATCH_DECISION_REQUIRED": (
        "Match needs a decision",
        "It resembles an existing Jira issue; a person must decide before anything is created.",
        "Reuse the issue, update it, or create a new one anyway with a reason.",
    ),
    # INPROOM-322: the central classification cap applies to matching
    "CLASSIFICATION_EXCEEDS_PROJECT": (
        "Jira source above the project's classification",
        "The migrated Jira source is classified above what this project may use, so its issues cannot be "
        "matched or shown.",
        "Ask a project admin to adjust the source policy or the project's classification cap, then match "
        "again.",
    ),
    # INPROOM-317: read-time source visibility in the write plan
    "SOURCE_HIDDEN": (
        "Written from a hidden source",
        "This item was written from a requirement whose source you may no longer see, so it is withheld.",
        "Restore access to the source, or regenerate the item from the current baseline.",
    ),
    "REMOTE_CHANGED": (
        "Changed in Jira",
        "The Jira issue this item reuses or updates changed (or disappeared) since the decision.",
        "Scan Jira again if needed, review the issue, then decide again.",
    ),
    "EMPTY_TREE": (
        "Nothing to publish",
        "The breakdown tree has no Epics, Stories or Subtasks yet.",
        "Generate a breakdown or add nodes by hand.",
    ),
    "ISSUE_TYPE_MISSING": (
        "No matching Jira issue type",
        "The target Jira project has no issue type mapped to this kind of node.",
        "Map an issue type in the Jira source's settings, or choose another target.",
    ),
    "REQUIRED_FIELDS_UNKNOWN": (
        "Required fields unknown",
        "Jira's create screen for this issue type could not be read.",
        "Discover the Jira source's schema again.",
    ),
    "REQUIRED_FIELD_UNFILLED": (
        "Required Jira field missing",
        "Jira requires a field on this issue type that the node does not fill.",
        "Set the field's value in the node's Jira fields.",
    ),
    "CREDENTIAL_INVALID": (
        "Reauthorization needed",
        "The provider rejected the stored token: it expired, was revoked, or its account lost access.",
        "Reauthorize the connection with a new token.",
    ),
    "REVOKED": (
        "Disconnected",
        "This connection was revoked in INPROOM and its token destroyed. Nothing syncs through it.",
        "Create a new connection and adopt this connection's sources.",
    ),
    "SOURCE_NOT_ACCESSIBLE": (
        "Source no longer accessible",
        "The token can no longer read this source.",
        "Grant the token access again, or remove the source.",
    ),
    "REPOSITORY_NOT_ACCESSIBLE": (
        "Repository not accessible",
        "The token can no longer read this repository; it is paused and out of the sync scope.",
        "Grant the token read access to the repository, then reauthorize or check the connection.",
    ),
    "BRANCH_NOT_FOUND": (
        "Branch missing",
        "A selected branch no longer exists; the repository is paused.",
        "Update the repository's branches on the Sources page.",
    ),
    "JIRA_PROJECT_NOT_ACCESSIBLE": (
        "Jira project not accessible",
        "The account can no longer browse this Jira project; it is paused.",
        "Restore Browse permission for the account, then check the connection.",
    ),
    "SPACE_NOT_ACCESSIBLE": (
        "Confluence space not accessible",
        "The account can no longer read this space; it is paused.",
        "Restore read access to the space, then check the connection.",
    ),
    "SPACE_CHANGED": (
        "Space key reused",
        "The space key now points at a different space, so the selection was not synced.",
        "Remove the space and select it again.",
    ),
    "NOT_FOUND_OR_NO_ACCESS": (  # INPROOM-353: e.g. the sprint read, refused by Jira
        "Not found or no access",
        "The provider answered that this is missing, or that the account may not read it.",
        "Check that the account still has access (for Jira boards: Browse projects), then refresh.",
    ),
    "DOWNLOAD_TOO_LARGE": (
        "Response too large",
        "The provider's answer was larger than INPROOM accepts, so it was not read.",
        "Contact support if this persists.",
    ),
    "PROVIDER_RATE_LIMITED": (
        "Provider rate limit",
        "The provider asked INPROOM to slow down; the sync will retry automatically.",
        "No action needed unless this persists; consider a less-shared token.",
    ),
    "PROVIDER_UNAVAILABLE": (
        "Provider unavailable",
        "The provider timed out or returned server errors; syncs retry with backoff.",
        "Check the provider's status page. Syncs resume automatically when it recovers.",
    ),
    "OBJECTSTORE_UNAVAILABLE": (
        "Content store unavailable",
        "INPROOM could not reach its object store to save or read source content; nothing partial was kept.",
        "Syncs retry automatically. If it persists, check the object store's health and credentials.",
    ),
    "SECRET_STORE_UNAVAILABLE": (
        "Secret store unavailable",
        "INPROOM could not reach the secret store that protects this connection's token; nothing was synced.",
        "Syncs resume automatically when it recovers. If it persists, ask the operator to check the KMS.",
    ),
    "SECRET_INTEGRITY": (
        "Stored token unreadable",
        "INPROOM cannot decrypt the token stored for this connection, so it cannot sync.",
        "Reauthorize the connection with a new token, or ask the operator to check the encryption keys.",
    ),
    "BLOB_MISSING": (
        "Stored content missing",
        "A stored original is no longer in the object store (retention purge, or removed outside INPROOM).",
        "Run Reconcile now to fetch the current content again.",
    ),
    "BLOB_CORRUPT": (
        "Stored content failed its integrity check",
        "The bytes read from the object store do not match their recorded sha256, so they were not used.",
        "Run Reconcile now to fetch the content again, and check the object store for tampering or faults.",
    ),
    "UNKNOWN_PRODUCER": (
        "Unknown derivative producer",
        "A derivative names a producer version this INPROOM release does not have, so it cannot be rebuilt.",
        "Invalidate the item's derivatives so they are rebuilt with the current producers.",
    ),
    "NOT_STORED": (
        "Original not stored",
        "The revision's original bytes are not stored (over the size limit, or removed by retention).",
        "Nothing to rebuild from; a newer revision of the item is processed normally.",
    ),
    "PRODUCER_FAILED": (
        "Could not process content",
        "The content could not be turned into this derivative (for example, malformed text or JSON).",
        "Check the item in its source; it is retried when the item changes or is invalidated.",
    ),
    "PARSE_MALFORMED": (
        "Document could not be read",
        "The file is damaged, truncated or not what its type says (for example, not UTF-8, or not a PDF).",
        "Open the file in its own application; re-save or re-export it, then upload it again.",
    ),
    "PDF_ENCRYPTED": (
        "PDF is password-protected",
        "The PDF needs a password to open, so INPROOM cannot read its text.",
        "Remove the password (or export an unprotected copy) and upload it again.",
    ),
    "NO_TEXT_LAYER": (
        "No text in the document",
        "No page of the PDF has a text layer: it is probably a scan. OCR is not available yet.",
        "Upload a text-based PDF or the original document (for example, the DOCX).",
    ),
    "EMPTY_DOCUMENT": (
        "Document is empty",
        "The document has no text or tables to index.",
        "Check that the right file was uploaded or that the page has content.",
    ),
    "UNSUPPORTED_FORMAT": (
        "Format not supported",
        "INPROOM cannot parse this file type (supported: PDF, DOCX, Markdown, HTML, plain text).",
        "Convert the document to a supported format.",
    ),
    "PARSE_LIMIT_EXCEEDED": (
        "Document too large to parse",
        "The document exceeds a parsing limit (pages, sections, text size, or a compressed file that expands "
        "too much).",
        "Split the document into smaller parts.",
    ),
    "CODE_SYNTAX_ERROR": (
        "Source file does not parse",
        "The file has a syntax error at the line shown, so its symbols could not be extracted.",
        "Fix the syntax in the repository; the next commit is indexed automatically.",
    ),
    "LONG_LINES_NOT_SCANNED": (
        "Some lines were not scanned",
        "Very long lines (usually minified or generated code) were skipped when looking for symbols.",
        "Nothing to do for generated code; otherwise split the long lines.",
    ),
    "INVALID_CITATION": (
        "The citation is malformed",
        "A citation in a provenance batch has an unknown kind, a missing field or an invalid value; "
        "only that citation fails.",
        "Fix the field named in the detail and resolve the citation again.",
    ),
    "EMBEDDING_UNAVAILABLE": (
        "Embedding provider unavailable",
        "The embedding provider timed out, failed or is not configured; nothing was recorded against chunks.",
        "The embed job retries with backoff. Check INPROOM_EMBEDDING_* settings and the provider's status.",
    ),
    "EMBEDDING_CREDENTIAL_INVALID": (
        "Embedding API key rejected",
        "The embedding provider rejected the configured API key.",
        "Rotate INPROOM_EMBEDDING_API_KEY in the deployment secrets; the embed job retries.",
    ),
    "EMBEDDING_REJECTED": (
        "The provider rejected this chunk",
        "The embedding provider refused this input (a 4xx, a malformed response or wrong dimensions).",
        "See the index failures list for the reason; fix the model settings, then reindex embeddings.",
    ),
    "UPSTREAM_FAILED": (
        "Built from a failed input",
        "This derived output (for example retrieval chunks) is built from the document's parse, "
        "which failed; the parse failure is the one to fix.",
        "Fix the parse failure (see the parse failures list); the dependent output is rebuilt with it.",
    ),
    "NEWER_REVISION": (
        "A newer version exists",
        "The cited revision is no longer the item's current one; the item changed after it was cited.",
        "Re-read the current revision before relying on the citation.",
    ),
    "SOURCE_SYNC_FAILING": (
        "Source sync is failing",
        "The source's latest syncs failed, so newer changes may be missing from what is cited.",
        "Check the source's status on the Sources page; it recovers automatically when the provider does.",
    ),
    "SOURCE_SYNC_STALE": (
        "Source sync is out of date",
        "The source has not synced successfully for more than three sync intervals.",
        "Check that the worker is running and the connection is healthy; use Reconcile now.",
    ),
    "SOURCE_NEVER_SYNCED": (
        "Source not synced yet",
        "The source has not completed a sync yet, so its content may be incomplete.",
        "Wait for the first sync, or use Reconcile now.",
    ),
    "CODE_BRANCH_BEHIND": (
        "Branch has moved on",
        "The branch head is newer than the commit this code was verified at; it is being re-indexed.",
        "Re-read once indexing catches up (see the code snapshots list).",
    ),
    "PROVIDER_HAS_NEWER_VERSION": (
        "Provider has a newer version",
        "The provider lists a newer version of this item than the one INPROOM stored.",
        "The next sync stores it; use Reconcile now if it is urgent.",
    ),
    "PROVIDER_CHANGED_AFTER_RETRIEVAL": (
        "Changed after retrieval",
        "The provider reports a change to this item after INPROOM retrieved the cited revision.",
        "Re-read the current revision after the next sync.",
    ),
    "PROVIDER_ERROR": (
        "Unexpected provider response",
        "The provider returned an unexpected error.",
        "Retry with Reconcile now; contact support if it persists.",
    ),
    "PROCESS_STEP_BUSY": (  # INPROOM-280
        "Process step in progress",
        "Another worker is still running this process step, so this one waits instead of sending it twice.",
        "Nothing; it retries shortly.",
    ),
    "PARSE_PENDING": (  # INPROOM-306
        "Waiting for documents",
        "A requirement analysis waits until the documents it uses have been read.",
        "Nothing; it continues when they are ready, or fails with PARSE_TIMEOUT after the wait limit.",
    ),
    "SETTLED_AS_FAILED": (  # INPROOM-280
        "Settled as failed",
        "A project admin decided that a process action whose result was unknown failed.",
        "Nothing; the process follows its retries or its failed transition.",
    ),
    "NOT_SENT": (  # INPROOM-293
        "Write not sent",
        "A tool write never reached the provider (for example, the connection was refused);"
        " nothing was written.",
        "Call the tool again: it sends the same approved proposal once.",
    ),
    "SENDER_STOPPED": (  # INPROOM-299
        "Sender stopped",
        "A tool write was being sent when its sender stopped, so whether it was written is unknown.",
        "Check the target system, then a project admin settles it: send again, or fail.",
    ),
    "INTERNAL_ERROR": (
        "Sync error",
        "INPROOM hit an unexpected error while syncing; it retries automatically.",
        "Contact support with the job id if this persists.",
    ),
    "LEASE_EXPIRED": (
        "Worker stopped",
        "A sync worker stopped while running this job; the job was retried.",
        "No action needed.",
    ),
    "EXCESS_PRIVILEGE": (
        "More access than needed",
        "The token can write, but INPROOM only reads here.",
        "Replace it with a read-only token (least privilege).",
    ),
    "PLAN_CHANGED": (
        "Scan superseded",
        "The migration plan's source or scope changed while this scan was waiting or running.",
        "Run a new scan of the current plan, review it, then confirm.",
    ),
    "TOO_MANY_ISSUES": (
        "Jira project too large to inventory at once",
        "The migration scan stopped at 50,000 issues so it does not run unbounded.",
        "Set 'issues updated since' on the migration plan to narrow the history, then scan again.",
    ),
    "STALE": (
        "Data is stale",
        "No successful sync for more than 3 sync intervals.",
        "Use Reconcile now; if it fails, check the connection.",
    ),
    "SYNC_TRUNCATED": (
        "Too many pages",
        "The space has more pages than one sync reads, so part of it was not synced.",
        "Narrow the space with labels or page trees.",
    ),
    "NO_EPIC_TYPE": ("No epic type", "The Jira project has no epic-level issue type.", "No action needed."),
    "NO_STORY_POINTS_FIELD": (
        "No story points field",
        "No story points field was found in the Jira project.",
        "Map one on the Jira source page if the project uses estimates.",
    ),
    "NO_BOARD": (
        "No board",
        "The Jira project has no board, so sprints are unavailable.",
        "No action needed.",
    ),
    "OVERRIDE_TARGET_REMOVED": (
        "Mapped field removed",
        "A field override points at a Jira field that no longer exists.",
        "Update the mapping on the Jira source page.",
    ),
    # ---- publishing a breakdown (INPROOM-331)
    "PARENT_FAILED": (
        "Parent not published",
        "This item was not sent because its parent did not reach Jira.",
        "Fix why the parent failed, then publish again: the run resumes at the parent.",
    ),
    "APPROVAL_STALE": (
        "Approval no longer counts",
        "The approval stopped counting while publishing (a newer review, a source change, expiry, or an "
        "approver's lost rights), so nothing more was sent. Items already in Jira stay done.",
        "Have the breakdown accepted again, then publish. An item already in Jira is never created again: "
        "publishing refuses an approval that would create it.",
    ),
    "ACCESS_REVOKED": (
        "Publisher lost access",
        "The person who started publishing may no longer publish in this project, so the run stopped.",
        "A project admin or product owner publishes again: items already in Jira are not sent twice.",
    ),
}


def explain(code: str | None) -> dict[str, Any] | None:
    if not code:
        return None
    title, explanation, action = CATALOG.get(
        code, ("Problem", "The connector reported an error.", "Check the connection or contact support.")
    )
    return {"code": code, "title": title, "explanation": explanation, "action": action}
