import type { components } from "./api-schema";

/** Requirement intake (UX for INPROOM-46 / INPROOM-307): types and plain-language labels. */
export type Draft = components["schemas"]["Draft"];
export type DraftSummary = components["schemas"]["DraftSummary"];
export type DraftDocument = components["schemas"]["DraftDocument"];
export type DraftRevision = components["schemas"]["DraftRevision"];
export type Analysis = components["schemas"]["Analysis"];
export type RequirementItem = components["schemas"]["RequirementItem"];
export type Finding = components["schemas"]["FindingOut"];
export type Citation = components["schemas"]["RequirementCitation"];
export type Note = components["schemas"]["Note"];
export type Baseline = components["schemas"]["Baseline"];
export type FileResult = components["schemas"]["FileResult"];

export const ACCEPT = ".pdf,.docx,.md,.markdown,.html,.htm,.txt,application/pdf,text/markdown,text/html,text/plain";
export const MAX_TEXT = 50_000;
export const MAX_FILES = 20;
export const ACTIVE = ["queued", "waiting", "running"];

export const KIND_LABEL: Record<string, string> = {
  functional: "Functional",
  non_functional: "Non-functional",
  constraint: "Constraints",
  assumption: "Assumptions",
};

export const FINDING_LABEL: Record<string, string> = {
  ambiguity: "Ambiguous",
  conflict: "Conflicts",
  duplicate: "Duplicates",
  missing_constraint: "Missing constraints",
  open_question: "Open questions",
  missing_acceptance_criteria: "No acceptance criteria",
  vague_wording: "Vague wording",
  insufficient_detail: "Not enough detail",
  low_confidence: "Low confidence",
  parse_failed: "Documents that could not be read",
  source_inaccessible: "Documents not available",
  uncited: "Not kept: no source",
};

export const STATE_LABEL: Record<string, string> = {
  queued: "Queued: the analysis starts shortly.",
  waiting: "Waiting for documents to be read. It continues on its own.",
  running: "Analysing…",
  succeeded: "Analysed.",
  failed: "The analysis failed.",
};

/** What to do about an error code, in plain words. */
export const NEXT_STEP: Record<string, string> = {
  UNSUPPORTED_MEDIA_TYPE: "Upload a PDF, DOCX, Markdown, HTML or plain-text file.",
  DOCUMENT_TOO_LARGE: "Split the file or ask an admin about the size limit.",
  EMPTY_DOCUMENT: "The file is empty: choose another one.",
  DOCUMENT_INFECTED: "The malware scanner refused this file. Check it with your security team.",
  SCAN_LIMIT_EXCEEDED: "The file is too large for the malware scanner: split it.",
  SCANNER_UNAVAILABLE: "The malware scanner is unavailable: try again in a minute.",
  UPLOADS_NOT_ALLOWED: "Uploads are turned off in the project settings: ask a project admin.",
  PROJECT_ARCHIVED: "The project is archived: restore it to make changes.",
  TOO_MANY_FILES: `Send at most ${MAX_FILES} files at a time.`,
  PARSE_TIMEOUT: "Some documents were never read. Check them under Sources, then analyse again.",
  ACCESS_REVOKED: "You can no longer edit requirements in this project: ask a project admin.",
  MODEL_NOT_CONFIGURED: "No model is configured for this deployment: ask an administrator.",
  MODEL_POLICY_DENIED: "The project's model policy allows no configured model: ask a project admin.",
  MODEL_REFUSED: "The model declined. Rephrase the text, then analyse again.",
  MODEL_OUTPUT_INVALID: "The model's answer was unusable. Analyse again.",
  MODEL_BUDGET_EXCEEDED: "The model budget is used up: ask an administrator.",
  PRECONDITION_FAILED: "Someone changed this meanwhile: reload the page and try again.",
  BASELINE_NOT_READY: "Finish the review first.",
  FORBIDDEN: "You don't have permission to do this.",
};

export const nextStep = (code?: string | null) =>
  (code && NEXT_STEP[code]) ?? (code?.startsWith("MODEL_") ? "Try again in a few minutes." : "Try again, or ask a project admin.");

export function bytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

export function grouped<T extends { kind: string }>(rows: T[], order: string[]): [string, T[]][] {
  const kinds = [...order, ...rows.map((r) => r.kind).filter((k) => !order.includes(k))];
  return [...new Set(kinds)].map((k) => [k, rows.filter((r) => r.kind === k)] as [string, T[]]).filter(([, r]) => r.length);
}

/** Typed text split into paragraphs exactly as the API numbers them for citations (blank-line separated). */
export const paragraphs = (text: string) =>
  (text ?? "").split(/\n\s*\n/).map((p) => p.trim()).filter(Boolean);
