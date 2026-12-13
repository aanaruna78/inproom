"use server";

import { revalidatePath } from "next/cache";
import { redirect } from "next/navigation";

import { apiClient, asProblem } from "@/lib/api";
import type { FormState } from "@/lib/form-state";
import { nextStep } from "@/lib/requirements";

/** Server actions of the Requirements Gathering pages (INPROOM-307). The API decides everything. */

const str = (form: FormData, name: string) => String(form.get(name) ?? "");

function failed(error: unknown, status: number, values?: Record<string, string>): FormState {
  const p = asProblem(error, status);
  const said =
    p.code === "FORBIDDEN"
      ? `You don't have permission to do this (requires ${p.required_permission ?? "a higher role"}).`
      : p.code === "PRECONDITION_FAILED"
        ? "This changed elsewhere while you were editing. Reload the page to see the latest version, then try again."
        : (p.detail ?? p.title);
  const step = p.code === "FORBIDDEN" || p.code === "PRECONDITION_FAILED" ? "" : ` ${nextStep(p.code)}`;
  return { status: "error", message: `${said}${step}`, code: p.code, values, traceId: p.trace_id };
}

const draftPath = (projectId: string, draftId: string) => `/projects/${projectId}/requirements/${draftId}`;

export async function createDraft(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const values = { title: str(form, "title"), text: str(form, "text") };
  const api = await apiClient(`/projects/${projectId}/requirements`);
  const { data, error, response } = await api.POST("/v1/projects/{project_id}/requirements", {
    params: { path: { project_id: projectId }, header: { "Idempotency-Key": str(form, "idempotency_key") } },
    body: values,
  });
  if (error || !data) return failed(error, response.status, values);
  redirect(draftPath(projectId, data.id));
}

export async function saveDraft(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const draftId = str(form, "draft_id");
  const values = { title: str(form, "title"), text: str(form, "text") };
  const api = await apiClient(draftPath(projectId, draftId));
  const { data, error, response } = await api.PATCH("/v1/projects/{project_id}/requirements/{draft_id}", {
    params: { path: { project_id: projectId, draft_id: draftId }, header: { "If-Match": `"${str(form, "version")}"` } },
    body: values,
  });
  if (error || !data) return failed(error, response.status, values);
  revalidatePath(draftPath(projectId, draftId));
  return { status: "success", message: `Saved as revision ${data.revision}.` };
}

export async function removeDocument(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const draftId = str(form, "draft_id");
  const api = await apiClient(draftPath(projectId, draftId));
  const { error, response } = await api.DELETE("/v1/projects/{project_id}/requirements/{draft_id}/documents/{document_id}", {
    params: { path: { project_id: projectId, draft_id: draftId, document_id: str(form, "document_id") } },
  });
  if (error || response.status !== 204) return failed(error, response.status);
  revalidatePath(draftPath(projectId, draftId));
  return { status: "success", message: `${str(form, "filename")} is no longer used (the project keeps it).` };
}

export async function analyze(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const draftId = str(form, "draft_id");
  const api = await apiClient(draftPath(projectId, draftId));
  const { data, error, response } = await api.POST("/v1/projects/{project_id}/requirements/{draft_id}/analyses", {
    params: { path: { project_id: projectId, draft_id: draftId }, header: { "Idempotency-Key": str(form, "idempotency_key") } },
    body: { revision: Number(str(form, "revision")) },
  });
  if (error || !data) return failed(error, response.status);
  revalidatePath(draftPath(projectId, draftId));
  return { status: "success", message: `Analysis of revision ${data.revision} queued.` };
}

export async function reviewItem(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const draftId = str(form, "draft_id");
  const review = str(form, "review") as "confirmed" | "edited" | "rejected";
  const text = str(form, "text");
  const api = await apiClient(draftPath(projectId, draftId));
  const { data, error, response } = await api.PATCH(
    "/v1/projects/{project_id}/requirements/{draft_id}/analyses/{analysis_id}/items/{item_id}",
    {
      params: {
        path: { project_id: projectId, draft_id: draftId, analysis_id: str(form, "analysis_id"), item_id: str(form, "item_id") },
        header: { "If-Match": `"${str(form, "version")}"` },
      },
      body: review === "edited" ? { review, text } : { review },
    },
  );
  if (error || !data) return failed(error, response.status, { text });
  revalidatePath(draftPath(projectId, draftId));
  return { status: "success", message: `Requirement ${data.n} ${review}.` };
}

export async function addItem(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const draftId = str(form, "draft_id");
  const values = { text: str(form, "text"), kind: str(form, "kind") };
  const api = await apiClient(draftPath(projectId, draftId));
  const { data, error, response } = await api.POST(
    "/v1/projects/{project_id}/requirements/{draft_id}/analyses/{analysis_id}/items",
    {
      params: { path: { project_id: projectId, draft_id: draftId, analysis_id: str(form, "analysis_id") } },
      body: { text: values.text, kind: values.kind as "functional" },
    },
  );
  if (error || !data) return failed(error, response.status, values);
  revalidatePath(draftPath(projectId, draftId));
  return { status: "success", message: `Requirement ${data.n} added.` };
}

export async function resolveFinding(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const draftId = str(form, "draft_id");
  const resolved = str(form, "resolved") === "true";
  const api = await apiClient(draftPath(projectId, draftId));
  const { error, response } = await api.PATCH(
    "/v1/projects/{project_id}/requirements/{draft_id}/analyses/{analysis_id}/findings/{finding_id}",
    {
      params: {
        path: { project_id: projectId, draft_id: draftId, analysis_id: str(form, "analysis_id"), finding_id: str(form, "finding_id") },
        header: { "If-Match": `"${str(form, "version")}"` },
      },
      body: { resolved, note: str(form, "note") || null },
    },
  );
  if (error || !response.ok) return failed(error, response.status, { note: str(form, "note") });
  revalidatePath(draftPath(projectId, draftId));
  return { status: "success", message: resolved ? "Marked resolved." : "Reopened." };
}

export async function addNote(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const draftId = str(form, "draft_id");
  const api = await apiClient(draftPath(projectId, draftId));
  const { error, response } = await api.POST("/v1/projects/{project_id}/requirements/{draft_id}/notes", {
    params: { path: { project_id: projectId, draft_id: draftId } },
    body: { text: str(form, "text") },
  });
  if (error || !response.ok) return failed(error, response.status, { text: str(form, "text") });
  revalidatePath(draftPath(projectId, draftId));
  return { status: "success", message: "Note added." };
}

export async function approve(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const draftId = str(form, "draft_id");
  const api = await apiClient(draftPath(projectId, draftId));
  const { data, error, response } = await api.POST("/v1/projects/{project_id}/requirements/{draft_id}/approve", {
    params: { path: { project_id: projectId, draft_id: draftId }, header: { "If-Match": `"${str(form, "version")}"` } },
  });
  if (error || !data) return failed(error, response.status);
  revalidatePath(draftPath(projectId, draftId));
  return { status: "success", message: `Approved: ${data.requirements.length} requirements in the baseline.` };
}
