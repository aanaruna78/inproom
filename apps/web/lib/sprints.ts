import type { components } from "./api-schema";

/** The sprint board (INPROOM-353 / story INPROOM-51): types and plain-language labels. The board reads what the
 * Jira sync keeps, never Jira itself. */
export type SprintList = components["schemas"]["SprintList"];
export type SprintBoard = components["schemas"]["SprintBoard"];
export type SprintIssuePage = components["schemas"]["IssuePage"];
export type SprintIssue = components["schemas"]["Issue"];
export type SourceFreshness = components["schemas"]["SourceFreshness"];
export type Load = components["schemas"]["Load"];
export type Tally = components["schemas"]["Tally"];

export const CATEGORIES = ["todo", "in_progress", "done"] as const;
export type Category = (typeof CATEGORIES)[number];
export const CATEGORY_LABEL: Record<Category, string> = { todo: "To do", in_progress: "In progress", done: "Done" };

export const STATE_LABEL: Record<string, string> = { active: "Active", future: "Future", closed: "Closed" };

/** "13" or "2.5": points as Jira shows them. */
export const pts = (n: number) => (Number.isInteger(n) ? String(n) : n.toFixed(1));

/** "5 issues, 13 points (2 not estimated)". */
export function tally(t: Tally): string {
  const issues = `${t.issues} ${t.issues === 1 ? "issue" : "issues"}`;
  const points = `${pts(t.points)} ${t.points === 1 ? "point" : "points"}`;
  return t.unestimated ? `${issues}, ${points} (${t.unestimated} not estimated)` : `${issues}, ${points}`;
}

const day = (iso: string) => new Date(iso).toLocaleDateString("en-GB", { timeZone: "UTC", day: "numeric", month: "short", year: "numeric" });

/** "7 Dec 2026 – 18 Dec 2026", or what is known. */
export function dates(s: { start_at?: string | null; end_at?: string | null }): string {
  if (s.start_at && s.end_at) return `${day(s.start_at)} – ${day(s.end_at)}`;
  if (s.start_at) return `from ${day(s.start_at)}`;
  return "not started";
}

export const when = (iso?: string | null) =>
  iso ? new Date(iso).toLocaleString("en-GB", { timeZone: "UTC", dateStyle: "medium", timeStyle: "short" }) + " UTC" : "never";

/** The hidden-items notice: counts and reasons only, never which issues (agreed 2026-12-21). */
export function hiddenLines(h: SprintBoard["hidden"]): string[] {
  const out: string[] = [];
  const n = (k: number) => `${k} ${k === 1 ? "issue" : "issues"}`;
  if (h.withheld) out.push(`${n(h.withheld)} hidden by the source's security settings.`);
  if (h.outside_source) out.push(`${n(h.outside_source)} in this sprint ${h.outside_source === 1 ? "belongs" : "belong"} to another Jira project, outside this project's sources.`);
  if (h.not_synced) out.push(`${n(h.not_synced)} in this sprint ${h.not_synced === 1 ? "is" : "are"} not synced yet: they appear after the next sync.`);
  return out;
}
