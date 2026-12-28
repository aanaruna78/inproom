import type { components } from "./api-schema";

/** Story readiness (INPROOM-358 / story INPROOM-52): types and plain-language labels. Readiness reads what the
 * Jira sync keeps and never writes to Jira. */
export type ReadinessRun = components["schemas"]["ReadinessRun"];
export type ReadinessStory = components["schemas"]["ReadinessStory"];
export type ReadinessStoryDetail = components["schemas"]["ReadinessStoryDetail"];
export type ReadinessFinding = components["schemas"]["ReadinessFinding"];

export const STATUSES = ["review", "clarification", "ready"] as const;
export type Status = (typeof STATUSES)[number];
export const STATUS_LABEL: Record<Status, string> = { review: "Needs review", clarification: "Needs clarification", ready: "Ready" };
export const STATUS_HINT: Record<Status, string> = {
  review: "A conflict, a cycle or a blocker someone has to decide on.",
  clarification: "Something the product owner can answer: criteria, description, estimate, missing context.",
  ready: "Nothing found that stops the team starting.",
};

export const CHECK_LABEL: Record<string, string> = {
  criteria: "Acceptance criteria",
  description: "Description",
  estimate: "Estimate",
  dependencies: "Dependencies",
  context: "Links and project documents",
};
export const OUTCOME_LABEL: Record<string, string> = { passed: "Passed", failed: "Found something", not_checked: "Not checked" };

export const KIND_LABEL: Record<string, string> = {
  missing_criteria: "No acceptance criteria",
  untestable_criterion: "Criterion that cannot be tested",
  missing_description: "No description",
  too_little_text: "Description too thin",
  not_estimated: "Not estimated",
  open_blocker: "Open blocker",
  hidden_blocker: "Blocker you cannot see",
  cycle: "Dependency cycle",
  missing_context: "Missing context",
  ambiguity: "Ambiguity",
  conflict: "Conflicts with a document",
  possible_dependency: "Possible dependency",
};

export const WHERE_LABEL: Record<string, string> = {
  done: "done",
  same_sprint: "in this sprint",
  later_sprint: "planned in a later sprint",
  other_sprint: "in another active sprint",
  no_sprint: "in no sprint",
};

export const RUN_LABEL: Record<ReadinessRun["status"], string> = {
  queued: "Queued",
  running: "Analysing",
  succeeded: "Finished",
  partial: "Finished, partly",
  failed: "Failed",
};

export const active = (r?: ReadinessRun | null) => r?.status === "queued" || r?.status === "running";

/** A scope as one select value: `sprint:<id>` or `backlog:<source id>`. */
export type Scope = { kind: "sprint"; id: string } | { kind: "backlog"; id: string };
export function parseScope(value: string | undefined): Scope | null {
  const [kind, id] = (value ?? "").split(":");
  if (!id) return null;
  if (kind === "sprint" || kind === "backlog") return { kind, id };
  return null;
}
export const scopeValue = (s: Scope) => `${s.kind}:${s.id}`;

const n = (k: number, one: string, many = `${one}s`) => `${k} ${k === 1 ? one : many}`;

/** What a run did not analyse or check, in plain words (counts only). */
export function runNotes(run: ReadinessRun): string[] {
  const c = run.counts ?? {};
  const out: string[] = [];
  if (c.not_analysed) out.push(`${n(c.not_analysed, "issue")} that ${c.not_analysed === 1 ? "is not a story was" : "are not stories were"} not analysed.`);
  if (c.hidden) out.push(`${n(c.hidden, "issue")} hidden by the source's security settings ${c.hidden === 1 ? "was" : "were"} not analysed.`);
  if (c.left_out) out.push(`${n(c.left_out, "story", "stories")} over the limit of 200 per run ${c.left_out === 1 ? "was" : "were"} not analysed: the most recently updated were.`);
  if (c.findings_dropped) out.push(`${n(c.findings_dropped, "model finding")} without a valid citation ${c.findings_dropped === 1 ? "was" : "were"} left out.`);
  return out;
}

/** The citation's words: a story field, an issue, or a document. */
export function citationText(c: Record<string, unknown>): string {
  if (c.type === "story") {
    const field = c.field === "acceptance_criteria" ? "acceptance criteria" : String(c.field ?? "");
    return `${c.key} ${field}${c.criterion ? ` #${c.criterion}` : ""}${c.item ? ` (paragraph ${c.item})` : ""}`;
  }
  if (c.type === "issue") return `${c.key} (${c.relation})`;
  if (c.type === "document") return `${c.title || c.external_id}${c.anchor ? ` › ${c.anchor}` : ""}`;
  return JSON.stringify(c);
}
