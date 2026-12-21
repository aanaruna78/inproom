import type { components } from "./api-schema";

/** The Breakdown page (UX for INPROOM-47 / INPROOM-316): types and plain-language labels. */
export type Tree = components["schemas"]["Tree"];
export type BreakdownNode = components["schemas"]["app__modules__breakdown__Node"];
export type Suggestion = components["schemas"]["Suggestion"];
export type BreakdownRun = components["schemas"]["Run"];
export type WritePlan = components["schemas"]["WritePlan"];
export type PlanItem = components["schemas"]["PlanItem"];
export type ReviewSummary = components["schemas"]["ReviewSummary"];
export type ReviewDetail = components["schemas"]["ReviewDetail"];
export type ReviewItem = components["schemas"]["ReviewItem"];
export type ItemDiff = components["schemas"]["ItemDiff"];
export type PublishRun = components["schemas"]["PublishRun"];
export type PublishItem = components["schemas"]["PublishItem"];
export type PublishSummary = components["schemas"]["PublishSummary"];
export type Trace = components["schemas"]["BreakdownTrace"];
export type TraceNode = components["schemas"]["TraceNode"];
export type TraceRequirement = components["schemas"]["TraceRequirement"];
/** An item as the paged reads return it (INPROOM-347/348): with its child count and, in lists spanning levels,
 * its path. */
export type Row = components["schemas"]["Row"];

/** Trees up to this many items open fully; larger ones load the Epics first and open on demand (agreed
 * 2026-12-21). */
export const OPEN_FULLY_UP_TO = 200;

/** One step of a path: "Epic › Story". */
export const pathText = (row: { path?: { title: string }[] }) => (row.path ?? []).map((p) => p.title).join(" › ");

/**
 * The restores to send for the ticked removed items (INPROOM-349): parents first, and one per removal, because
 * restoring any item brings back everything removed together with it (and raises their versions). An item
 * removed before migration 0055 has no removal id: it comes back with a ticked item above it when every item
 * between them was removed by the same person, at or after that item's removal (as the API restores them).
 */
export function restoreOps(picked: { id: string; version: number }[], removed: Row[]): { id: string; version: number }[] {
  const row = new Map(removed.map((r) => [r.id, r]));
  const depth = (id: string) => row.get(id)?.path?.length ?? 0;
  const kept: { id: string; version: number }[] = [];
  const withIt = (k: Row, r: Row) => {
    if (r.removal_id || k.removal_id) return !!r.removal_id && r.removal_id === k.removal_id;
    const steps = (r.path ?? []).map((s) => s.id);
    const at = steps.indexOf(k.id);
    if (at < 0) return false;
    return [...steps.slice(at + 1), r.id].every((id) => {
      const b = row.get(id);
      return !!b?.removed_at && !b.removal_id && b.removed_by === k.removed_by && b.removed_at >= k.removed_at!;
    });
  };
  for (const p of [...picked].sort((a, b) => depth(a.id) - depth(b.id))) {
    const r = row.get(p.id);
    if (r && kept.some((k) => row.has(k.id) && withIt(row.get(k.id)!, r))) continue;
    kept.push(p);
  }
  return kept;
}

/** The `open` list of the page's address with one id added or taken out. */
export function toggled(open: string[], id: string): string {
  return (open.includes(id) ? open.filter((o) => o !== id) : [...open, id]).join(",");
}

/** How a published item compares with its Jira issue (INPROOM-50), in plain words. */
export const LINK_STATE: Record<string, string> = {
  unchecked: "Not checked yet",
  in_sync: "Same as Jira",
  changed: "Changed in Jira",
  missing: "Missing in Jira",
  moved: "Moved in Jira",
  withheld: "Restricted in Jira",
  unlinked: "Unlinked",
};
/** The states a person has to settle. */
export const LINK_ATTENTION = ["changed", "missing", "moved"];
export const GAP_LABEL: Record<string, string> = { no_node: "No Story or Subtask", not_published: "Not in Jira yet" };

/** A tracked Jira field's name for people; a custom field keeps its id. */
export const linkField = (field: string) =>
  ({ summary: "Title", description: "Description", parent: "Parent", issuetype: "Issue type" })[field] ?? field;

/** A tracked value as text: a parent by its key, an option or issue type by its name. */
export function linkValue(value: unknown): string {
  if (value === null || value === undefined || value === "") return "empty";
  if (typeof value === "object") {
    const v = value as { type?: string; key?: string; name?: string; value?: string; id?: string };
    if (v.type !== "doc") return v.key ?? v.name ?? v.value ?? (v.id ? `type ${v.id}` : JSON.stringify(value));
  }
  return shownValue(value);
}

/** The breakdown review (INPROOM-48): statuses in plain words. */
export const REVIEW_STATUS: Record<string, string> = {
  in_review: "In review",
  changes_requested: "Changes requested",
  approved: "Approved",
  rejected: "Rejected",
};
export const VERSION_STATUS: Record<string, string> = {
  pending: "Waiting for a decision",
  approved: "Approved",
  stale: "Approval stale",
  rejected: "Rejected",
  superseded: "Superseded",
};
export const DIFF_STATE: Record<string, string> = {
  added: "Added",
  removed: "Removed",
  changed: "Changed",
  unchanged: "Unchanged",
  withheld: "Withheld",
};

/** An Atlassian Document Format value as readable text: paragraphs and headings on their own lines, list
 * entries as "- ". Anything else is shown as JSON. */
export function adfText(value: unknown): string {
  type Node = { type?: string; text?: string; content?: Node[] };
  const walk = (n: Node, depth: number): string[] => {
    if (n.type === "text") return [n.text ?? ""];
    const inner = (n.content ?? []).flatMap((c) => walk(c, n.type === "bulletList" ? depth + 1 : depth));
    if (n.type === "paragraph" || n.type === "heading") return [inner.join("")];
    if (n.type === "listItem") return inner.map((line, i) => (i === 0 ? `${"  ".repeat(Math.max(depth - 1, 0))}- ${line}` : line));
    return inner;
  };
  const doc = value as Node | null;
  if (!doc || doc.type !== "doc") return typeof value === "string" ? value : JSON.stringify(value);
  return walk(doc, 0).join("\n");
}

/** A payload value as text for the review tables. */
export function shownValue(value: unknown): string {
  if (value === null || value === undefined) return "not set";
  if (typeof value === "string") return value;
  if (typeof value === "object" && (value as { type?: string }).type === "doc") return adfText(value);
  return JSON.stringify(value);
}

export const ACTIVE_RUN = ["queued", "running"];

export const KIND_LABEL: Record<string, string> = { epic: "Epic", story: "Story", subtask: "Subtask" };
export const CHILD_OF: Record<string, string | null> = { epic: "story", story: "subtask", subtask: null };
export const ORIGIN_LABEL: Record<string, string> = { ai: "AI", user: "You wrote", imported: "From Jira" };

/** Contract fields in reading order; list fields hold {text, cites, assumption} items. */
export const TEXT_FIELDS: [string, string][] = [
  ["description", "Description"],
  ["user_problem", "User problem"],
  ["goal", "Goal"],
];
export const LIST_FIELDS: [string, string][] = [
  ["scope", "Scope"],
  ["non_goals", "Non-goals"],
  ["dependencies", "Dependencies"],
  ["risks", "Risks"],
  ["implementation_plan", "Implementation plan"],
  ["interfaces", "Interfaces"],
  ["expected_results", "Expected results"],
  ["acceptance_criteria", "Acceptance criteria"],
  ["done_criteria", "Done criteria"],
  ["evidence_needed", "Evidence needed"],
  ["open_questions", "Open questions"],
  ["assumptions", "Assumptions"],
];
/** A field's label for people: never its key (`user_problem` reads "User problem"). */
const FIELD_LABELS: Record<string, string> = Object.fromEntries([
  ...TEXT_FIELDS,
  ...LIST_FIELDS,
  ["tests", "Tests"],
  ["confidence", "Confidence"],
]);
export const fieldLabel = (key: string) =>
  FIELD_LABELS[key] ?? key.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase());
export const TEST_KINDS: [string, string][] = [
  ["positive", "Positive"],
  ["negative", "Negative"],
  ["boundary", "Boundary"],
  ["security", "Security"],
  ["integration", "Integration"],
  ["regression", "Regression"],
];

export const RUN_LABEL: Record<string, string> = {
  queued: "Queued: the run starts shortly.",
  running: "Working on suggestions…",
  succeeded: "Done: review the suggestions below.",
  failed: "The run failed.",
};

export const ACTION_LABEL: Record<string, string> = {
  generate: "Generate from the baseline",
  expand: "Expand",
  regenerate: "Regenerate",
  suggest_missing: "Suggest what is missing",
  match: "Match with Jira",
};

export const MATCH_LABEL: Record<string, string> = {
  reuse: "Already in Jira",
  update: "In Jira, scope differs",
  conflict: "Resembles Jira issues: decide",
  create: "New in Jira",
  unverified: "Not verified against Jira",
  unmatched: "Not matched",
};

export const DECISION_LABEL: Record<string, string> = {
  reuse: "Reuse the Jira issue",
  update: "Update the Jira issue",
  create_anyway: "Create a new issue anyway",
};

/** What to do about an error code, in plain words. */
export const NEXT_STEP: Record<string, string> = {
  BASELINE_NOT_FOUND: "Approve a requirements baseline first, then generate from it.",
  NOTHING_TO_BREAK_DOWN: "No requirement of the baseline is left to break down, or its sources are hidden from you.",
  NODE_REQUIRED: "Choose the Epic or Story to work on.",
  CANNOT_EXPAND: "A Subtask has no children: regenerate it instead.",
  RUN_IN_PROGRESS: "Wait for the current run to finish, then try again.",
  PARENT_NOT_ACCEPTED: "Accept the proposed parent first.",
  SUGGESTION_SETTLED: "Someone already decided on this suggestion: reload the page.",
  SUGGESTION_STALE: "The item changed after this was suggested: regenerate it to compare with the current version.",
  SOURCE_HIDDEN: "It was written from a source you can no longer see: generate again.",
  NOTHING_TO_CHANGE: "Change something first.",
  NOT_A_MIGRATION_PROJECT: "Matching with Jira is for migration projects only.",
  NOTHING_TO_MATCH: "Everything is matched. Match a single item again from its panel.",
  CANNOT_MATCH: "Subtasks follow their Story: decide on the Story.",
  JIRA_KEY_REQUIRED: "Choose the Jira issue.",
  UNKNOWN_JIRA_ISSUE: "That issue is not in the scanned Jira project, has another type, or is not visible to you.",
  REASON_REQUIRED: "Say why a new issue is needed.",
  INVALID_PARENT: "Epics hold Stories, and Stories hold Subtasks.",
  MODEL_REFUSED: "The model declined. Rephrase the item, then try again.",
  MODEL_OUTPUT_INVALID: "The model's answer was unusable. Try again.",
  MODEL_OVERLOADED: "The model is busy. Try again in a few minutes.",
  MODEL_NOT_CONFIGURED: "No model is configured for this deployment: ask an administrator.",
  MODEL_BUDGET_EXCEEDED: "The model budget is used up: ask an administrator.",
  ACCESS_REVOKED: "You can no longer edit requirements in this project: ask a project admin.",
  PROJECT_ARCHIVED: "The project is archived: restore it to make changes.",
  FORBIDDEN: "You don't have permission to do this.",
  // INPROOM-48: the breakdown review
  TREE_IN_REVIEW: "The breakdown is in review: wait for the decision, or ask the reviewer to request changes.",
  EMPTY_TREE: "Add at least one Epic first.",
  PLAN_BLOCKED: "Fix what the write plan lists, then submit again.",
  SOURCE_CHANGED: "A document the requirements cite was replaced: update the requirements baseline, then regenerate the breakdown.",
  REVIEW_SETTLED: "This review was already decided: reload the page.",
  APPROVAL_STALE: "Review the current version, then decide on it.",
  REVIEW_OUTDATED: "The breakdown changed since it was submitted: ask the contributor to submit it again.",
  NOTE_REQUIRED: "Say why in the note.",
  COMMENT_REF_UNKNOWN: "Comment only on items of this version.",
  SELF_APPROVAL_FORBIDDEN: "You submitted this version: another project admin or product owner decides it.",
  REVIEW_NOT_FOUND: "The review does not exist in this project.",
  // INPROOM-49: publishing
  PUBLISH_PREFLIGHT_FAILED: "Fix what the checks list, then publish again. Nothing was written.",
  PUBLISH_IN_PROGRESS: "The breakdown is being published: wait for the run to finish or stop.",
  ITEM_ALREADY_PUBLISHED: "Those items are already in Jira: they cannot be skipped or created again.",
  PUBLISH_NOTHING_TO_SETTLE: "Nothing waits to be settled: reload the page.",
  SETTLE_KEY_MISMATCH: "That issue is not this item: check the key in Jira, or settle it as not sent.",
  SETTLE_KEY_REQUIRED: "Enter the issue key you found in Jira.",
  TOOL_PROVIDER_UNAVAILABLE: "Jira could not be reached: try again in a few minutes.",
  // INPROOM-50: changes made in Jira
  LINK_NOT_FOUND: "This item is not linked to a Jira issue any more: reload the page.",
  MATCH_DECIDES: "Scan Jira again, then decide the match on the Breakdown page.",
  LINK_WITHHELD: "Ask a project admin about access to its sources.",
  NO_DIFFERENCE: "Someone already decided, or Jira matches again: reload the page.",
  REMOTE_CHANGED_AGAIN: "Reload the page to see Jira's newer value, then decide.",
  VALUE_NOT_SUPPORTED: "Keep ours, or change the value in Jira.",
  FIX_IN_JIRA: "Change the issue type back in Jira, then check again.",
  ISSUE_STILL_LINKED: "If the issue is no longer wanted, delete it in Jira first.",
  SUBTREE_CHANGED: "Reload the page to see what is below it now, then confirm again.",
  PUBLISH_UNSETTLED: "Publish again, or ask a project admin to settle that item on the Publish page.",
  // INPROOM-97: moving, copying, restoring and bulk changes
  INVALID_POSITION: "Reload the page: the items around it changed.",
  PARENT_REMOVED: "Restore the item above it first.",
  NOT_REMOVED: "It is already in the tree: reload the page.",
  BREAKDOWN_NODE_NOT_FOUND: "It was removed or moved meanwhile: reload the page.",
};

/** Publish run and item states, and item codes, in plain words (INPROOM-49). */
export const RUN_STATUS: Record<string, string> = {
  running: "Publishing",
  waiting: "Waiting for Jira",
  held: "Held: a project admin settles it",
  stopped: "Stopped",
  finished: "Finished",
  finished_with_failures: "Finished with failures",
};
export const ITEM_STATE: Record<string, string> = {
  pending: "Not sent yet",
  skipped: "Skipped",
  blocked: "Blocked",
  done: "Done",
  waiting: "Waiting",
  failed: "Failed",
  held: "Held",
};
export const ITEM_CODE: Record<string, string> = {
  JIRA_CONFLICT: "Changed in Jira since approval: edit and resubmit, or skip it.",
  JIRA_FIELD_INVALID: "Jira refused a field: fix the breakdown or the Jira project, then publish again.",
  JIRA_FORBIDDEN: "The connection's Jira account may not do this: ask a Jira admin, then publish again.",
  ISSUE_MOVED: "The issue was moved to another project: edit the breakdown, or skip it.",
  ISSUE_NOT_FOUND: "The issue is gone from Jira: edit the breakdown, or skip it.",
  ISSUE_TYPE_CHANGED: "The issue's type changed in Jira: match it again, or skip it.",
  PARENT_FAILED: "Its parent did not reach Jira: fix the parent, then publish again.",
  PARENT_NOT_PUBLISHED: "Its parent is not in Jira yet.",
  JIRA_UNAVAILABLE: "Jira did not answer after several tries: publish again to resume.",
  TOOL_PROVIDER_UNAVAILABLE: "Jira is busy or unreachable: it is sent again automatically.",
  TOOL_WRITE_IN_PROGRESS: "A send is in progress: it is checked again shortly.",
  PROCESS_EFFECT_UNKNOWN: "Jira may or may not have it: a project admin checks Jira and settles it.",
};

export const nextStep = (code?: string | null) =>
  (code && NEXT_STEP[code]) ?? (code?.startsWith("MODEL_") ? "Try again in a few minutes." : "Try again, or ask a project admin.");

/** Plan and validation codes, in plain words (the API's detail says the specifics). */
export const BLOCKER_LABEL: Record<string, string> = {
  NO_TARGET: "No Jira project is chosen",
  SCHEMA_UNAVAILABLE: "The Jira project's fields are not known yet",
  SOURCE_PAUSED: "The Jira source is paused or disconnected",
  PROJECT_READ_ONLY: "Jira is read-only for this project",
  NO_WRITE_PERMISSION: "The Jira credential cannot create issues",
  SCHEMA_CHANGED: "The Jira fields changed: review and confirm the target",
  EMPTY_TREE: "Nothing to publish yet",
  INVENTORY_STALE: "The Jira inventory is out of date: scan again",
  MATCH_REQUIRED: "Not matched with Jira yet",
  MATCH_DECISION_REQUIRED: "Decide: reuse, update or create",
  REMOTE_CHANGED: "Changed in Jira since it was matched",
  REQUIRED_FIELD_UNFILLED: "A field Jira requires is empty",
  REQUIRED_FIELDS_UNKNOWN: "Jira's required fields are unknown",
  ISSUE_TYPE_MISSING: "Jira has no issue type for it",
  NO_JIRA_SCHEMA: "No Jira fields to check against",
};

export type Item = { text: string; cites?: number[]; assumption?: boolean };

export function items(value: unknown): Item[] {
  return Array.isArray(value) ? (value as Item[]).filter((i) => i && typeof i.text === "string") : [];
}

/** Everything below an item, in tree order (INPROOM-344). `rows` are in tree order: parents come first. */
export function belowOf(rows: BreakdownNode[], id: string): BreakdownNode[] {
  const ids = new Set([id]);
  return rows.filter((r) => {
    if (!r.parent_id || !ids.has(r.parent_id)) return false;
    ids.add(r.id);
    return true;
  });
}

/** Children of each parent (null: the roots), in the API's tree order. */
export function childrenOf<T extends { parent_id?: string | null }>(rows: T[]): Map<string | null, T[]> {
  const out = new Map<string | null, T[]>();
  for (const r of rows) {
    const key = r.parent_id ?? null;
    out.set(key, [...(out.get(key) ?? []), r]);
  }
  return out;
}
