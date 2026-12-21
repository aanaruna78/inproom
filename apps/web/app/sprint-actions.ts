"use server";

import { revalidatePath } from "next/cache";

import { apiClient, asProblem } from "@/lib/api";
import type { FormState } from "@/lib/form-state";

/** Refresh now on the sprint board (INPROOM-353): queues the source's sync (the reconcile route, so
 * `project.source.manage`). A full sync when the issue facts are not built yet; the board never calls Jira. */
export async function refreshSprints(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = String(form.get("project_id"));
  const full = form.get("full") === "1";
  const api = await apiClient(`/projects/${projectId}/sprints`);
  const { data, error, response } = await api.POST("/v1/projects/{project_id}/sources/{kind}/{source_id}/reconcile", {
    params: { path: { project_id: projectId, kind: "jira", source_id: String(form.get("source_id")) } },
    body: { full },
  });
  if (error || !data) {
    const p = asProblem(error, response.status);
    const said =
      p.code === "FORBIDDEN"
        ? `You don't have permission to refresh (requires ${p.required_permission ?? "a higher role"}).`
        : (p.detail ?? p.title);
    return { status: "error", message: said, traceId: p.trace_id };
  }
  revalidatePath(`/projects/${projectId}/sprints`);
  return {
    status: "success",
    message:
      data.triggers > 1
        ? `A sync is already queued (${data.triggers} requests share it). Reload in a minute to see the new data.`
        : `${full ? "A full sync" : "A sync"} is queued. Reload in a minute to see the new data.`,
  };
}
