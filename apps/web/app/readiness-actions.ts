"use server";

import { revalidatePath } from "next/cache";
import { redirect } from "next/navigation";

import { apiClient, asProblem } from "@/lib/api";
import type { FormState } from "@/lib/form-state";
import { parseScope } from "@/lib/readiness";

/** Server actions of the Readiness page (INPROOM-358 / story INPROOM-52). The API decides everything. */

const str = (form: FormData, name: string) => String(form.get(name) ?? "");
const page = (projectId: string) => `/projects/${projectId}/readiness`;

function failed(error: unknown, status: number, values?: Record<string, string>, field?: string): FormState {
  const p = asProblem(error, status);
  const said =
    p.code === "FORBIDDEN"
      ? `You don't have permission to do this (requires ${p.required_permission ?? "a higher role"}).`
      : p.code === "STORY_CHANGED"
        ? "The story changed in Jira since this page was loaded. Reload, read its readiness again, then decide."
        : (p.detail ?? p.title);
  return { status: "error", message: said, code: p.code, values, field, traceId: p.trace_id };
}

/** Analyse: queue a readiness run of the chosen sprint or backlog, then show it. */
export async function analyse(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const scope = parseScope(str(form, "scope"));
  if (!scope) return { status: "error", message: "Choose a sprint or a backlog to analyse." };
  const api = await apiClient(page(projectId));
  const { data, error, response } = await api.POST("/v1/projects/{project_id}/readiness/runs", {
    params: { path: { project_id: projectId }, header: { "Idempotency-Key": str(form, "idempotency_key") } },
    body: scope.kind === "sprint" ? { sprint_id: scope.id, backlog: false } : { source_id: scope.id, backlog: true },
  });
  if (error || !data) return failed(error, response.status);
  redirect(`${page(projectId)}?scope=${encodeURIComponent(str(form, "scope"))}&run=${data.id}`);
}

/** Mark a story ready for the revision this page showed, with a reason. */
export async function overrideStory(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const issueId = str(form, "issue_id");
  const values = { reason: str(form, "reason") };
  if (!values.reason.trim()) return { status: "error", message: "Say why the story is ready anyway.", values, field: "reason" };
  const api = await apiClient(page(projectId));
  const { error, response } = await api.PUT("/v1/projects/{project_id}/readiness/stories/{issue_id}/override", {
    params: { path: { project_id: projectId, issue_id: issueId } },
    body: { reason: values.reason, revision_sha256: str(form, "revision_sha256") },
  });
  if (error) return failed(error, response.status, values, "reason");
  revalidatePath(page(projectId));
  return { status: "success", message: "Marked ready. The override lapses if the story changes in Jira." };
}

/** Withdraw the override: the computed status applies again. */
export async function withdrawOverride(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const api = await apiClient(page(projectId));
  const { error, response } = await api.DELETE("/v1/projects/{project_id}/readiness/stories/{issue_id}/override", {
    params: { path: { project_id: projectId, issue_id: str(form, "issue_id") } },
  });
  if (error) return failed(error, response.status);
  revalidatePath(page(projectId));
  return { status: "success", message: "Override withdrawn: the computed status applies again." };
}
