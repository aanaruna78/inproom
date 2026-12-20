"use server";

import { revalidatePath } from "next/cache";
import { redirect } from "next/navigation";

import { apiClient, asProblem } from "@/lib/api";
import { nextStep } from "@/lib/breakdown";
import type { FormState } from "@/lib/form-state";

/** Server actions of the Breakdown page (INPROOM-316). The API decides everything; nothing here writes to
 * Jira. */

const str = (form: FormData, name: string) => String(form.get(name) ?? "");
const page = (projectId: string) => `/projects/${projectId}/breakdown`;

function failed(error: unknown, status: number, values?: Record<string, string>): FormState {
  const p = asProblem(error, status);
  const said =
    p.code === "FORBIDDEN"
      ? `You don't have permission to do this (requires ${p.required_permission ?? "a higher role"}).`
      : p.code === "PRECONDITION_FAILED"
        ? "This changed elsewhere while you were editing. Reload the page to see the latest version, then try again."
        : (p.detail ?? p.title);
  const step = p.code === "FORBIDDEN" || p.code === "PRECONDITION_FAILED" ? "" : ` ${nextStep(p.code)}`;
  const stop = step && !/[.!?]$/.test(said) ? "." : "";
  return { status: "error", message: `${said}${stop}${step}`, code: p.code, values, traceId: p.trace_id };
}

export async function startRun(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const action = str(form, "action") as "generate" | "expand" | "regenerate" | "suggest_missing" | "match";
  const api = await apiClient(page(projectId));
  const body = {
    action,
    baseline_id: str(form, "baseline_id") || null,
    node_id: str(form, "node_id") || null,
    include_children: form.get("include_children") === "on",
    include_subtasks: form.get("include_subtasks") === "on",
  };
  const { data, error, response } = await api.POST("/v1/projects/{project_id}/breakdown/runs", {
    params: { path: { project_id: projectId }, header: { "Idempotency-Key": str(form, "idempotency_key") } },
    body,
  });
  if (error || !data) return failed(error, response.status);
  revalidatePath(page(projectId));
  return { status: "success", message: "Queued. Suggestions appear below as they are ready; nothing changes until you accept them." };
}

export async function addNode(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const values = { title: str(form, "title"), description: str(form, "description") };
  const api = await apiClient(page(projectId));
  const { data, error, response } = await api.POST("/v1/projects/{project_id}/breakdown/nodes", {
    params: { path: { project_id: projectId }, header: { "Idempotency-Key": str(form, "idempotency_key") } },
    body: {
      kind: str(form, "kind") as "epic" | "story" | "subtask",
      parent_id: str(form, "parent_id") || null,
      ...values,
    },
  });
  if (error || !data) return failed(error, response.status, values);
  revalidatePath(page(projectId));
  return { status: "success", message: `Added “${data.title}”.` };
}

/** Saves the title and the text fields that changed; each becomes a field you wrote. */
export async function editNode(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const nodeId = str(form, "node_id");
  const values: Record<string, string> = {};
  const fields: Record<string, unknown> = {};
  for (const [k, v] of form.entries()) {
    const list = k.startsWith("list:");
    if (!k.startsWith("field:") && !list) continue;
    const name = k.slice(list ? 5 : 6);
    const text = String(v);
    values[name] = text;
    if (text.replace(/\r\n/g, "\n") === str(form, `was:${name}`).replace(/\r\n/g, "\n")) continue;
    if (!text.trim()) fields[name] = null;
    else if (list) {
      // one entry per line; what a person writes stands on its own (no citation, not an assumption)
      fields[name] = text
        .split(/\r?\n/)
        .map((line) => line.trim())
        .filter(Boolean)
        .map((line) => ({ text: line, cites: [], assumption: false }));
    } else fields[name] = text;
  }
  const title = str(form, "title");
  values.title = title;
  const api = await apiClient(page(projectId));
  const { data, error, response } = await api.PATCH("/v1/projects/{project_id}/breakdown/nodes/{node_id}", {
    params: { path: { project_id: projectId, node_id: nodeId }, header: { "If-Match": `"${str(form, "version")}"` } },
    body: {
      ...(title !== str(form, "was:title") ? { title } : {}),
      ...(Object.keys(fields).length ? { fields: fields as never } : {}),
    },
  });
  if (error || !data) return failed(error, response.status, values);
  revalidatePath(page(projectId));
  return { status: "success", message: `Saved as revision ${data.revision}.` };
}

export async function decideSuggestion(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const action = str(form, "action") as "accept" | "reject";
  const chosen = form.getAll("field").map(String);
  const api = await apiClient(page(projectId));
  const { data, error, response } = await api.POST(
    "/v1/projects/{project_id}/breakdown/suggestions/{suggestion_id}/decision",
    {
      params: {
        path: { project_id: projectId, suggestion_id: str(form, "suggestion_id") },
        header: { "If-Match": `"${str(form, "version")}"` },
      },
      body: {
        action,
        ...(str(form, "kind") === "patch" && action === "accept" ? { fields: chosen } : {}),
        include_children: form.get("include_children") !== "off",
      },
    },
  );
  if (error || !data) return failed(error, response.status);
  revalidatePath(page(projectId));
  return { status: "success", message: action === "accept" ? "Accepted." : "Rejected." };
}

export async function decideMatch(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const decision = str(form, "decision") as "reuse" | "update" | "create_anyway";
  const values = { reason: str(form, "reason"), jira_key: str(form, "jira_key") };
  const api = await apiClient(page(projectId));
  const { data, error, response } = await api.POST("/v1/projects/{project_id}/breakdown/nodes/{node_id}/match", {
    params: {
      path: { project_id: projectId, node_id: str(form, "node_id") },
      header: { "If-Match": `"${str(form, "version")}"` },
    },
    body: {
      decision,
      jira_key: decision === "create_anyway" ? null : values.jira_key || null,
      reason: decision === "create_anyway" ? values.reason : null,
    },
  });
  if (error || !data) return failed(error, response.status, values);
  revalidatePath(page(projectId));
  return {
    status: "success",
    message: decision === "create_anyway" ? "It will be a new Jira issue." : `Linked to ${data.jira_key}.`,
  };
}

const review = (projectId: string) => `/projects/${projectId}/breakdown/review`;

/** Submits the breakdown for approval as the exact Jira changes it would cause (INPROOM-48). */
export async function submitReview(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const api = await apiClient(review(projectId));
  const { data, error, response } = await api.POST("/v1/projects/{project_id}/breakdown/reviews", {
    params: { path: { project_id: projectId }, header: { "Idempotency-Key": str(form, "idempotency_key") } },
  });
  if (error || !data) return failed(error, response.status);
  revalidatePath(review(projectId));
  revalidatePath(page(projectId));
  return {
    status: "success",
    message:
      response.status === 201
        ? `Submitted as submission ${data.submission}. The breakdown is locked until it is decided.`
        : `Nothing changed since submission ${data.submission}: it is still waiting for a decision.`,
  };
}

/** Accept, reject or request changes on exactly the submission shown; comments are per item. */
export async function decideReview(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const decision = str(form, "decision") as "accept" | "reject" | "request_changes";
  const note = str(form, "note");
  const comments: { ref: string; text: string }[] = [];
  const values: Record<string, string> = { note };
  for (const [k, v] of form.entries()) {
    if (!k.startsWith("comment:")) continue;
    values[k] = String(v);
    if (String(v).trim()) comments.push({ ref: k.slice(8), text: String(v).trim() });
  }
  const api = await apiClient(review(projectId));
  const { data, error, response } = await api.POST("/v1/projects/{project_id}/breakdown/reviews/{review_id}/decision", {
    params: {
      path: { project_id: projectId, review_id: str(form, "review_id") },
      header: { "Idempotency-Key": str(form, "idempotency_key") },
    },
    body: {
      decision,
      submission: Number(str(form, "submission")),
      proposal_version: Number(str(form, "proposal_version")),
      proposal_sha256: str(form, "proposal_sha256"),
      note: note.trim() || null,
      comments,
    },
  });
  if (error || !data) return failed(error, response.status, values);
  revalidatePath(review(projectId));
  revalidatePath(page(projectId));
  const said: Record<string, string> = {
    accept: data.status === "approved" ? "Approved." : "Your approval is recorded; more approvals are needed.",
    request_changes: "Changes requested. The breakdown can be edited again.",
    reject: "Rejected. The breakdown can be edited again.",
  };
  return { status: "success", message: said[decision] };
}

const publishPage = (projectId: string) => `/projects/${projectId}/breakdown/publish`;

/** Publish the approved review, or resume its run (INPROOM-333). Items not included are skipped, and so are
 * their children; `candidates` are the items that may still be left out (not yet in Jira). */
export async function publishBreakdown(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  // The item boxes of the Publish form, or an explicit list (the conflict view's "Skip this item").
  const included = new Set(form.getAll("include").map(String));
  const listed = form.get("skip_list");
  const skip =
    listed !== null
      ? String(listed).split(",").filter(Boolean)
      : str(form, "candidates")
          .split(",")
          .filter((ref) => ref && !included.has(ref));
  const api = await apiClient(publishPage(projectId));
  const { data, error, response } = await api.POST("/v1/projects/{project_id}/breakdown/publish", {
    params: { path: { project_id: projectId }, header: { "Idempotency-Key": str(form, "idempotency_key") } },
    body: {
      review_id: str(form, "review_id"),
      submission: Number(str(form, "submission")),
      proposal_sha256: str(form, "proposal_sha256"),
      skip,
    },
  });
  if (error || !data) {
    const out = failed(error, response.status);
    const checks = (error as { checks?: { check: string; ok: boolean; reason?: string | null }[] } | undefined)?.checks;
    const failedChecks = (checks ?? []).filter((c) => !c.ok);
    if (failedChecks.length) out.message = `${out.message} ${failedChecks.map((c) => `${c.check}: ${c.reason}`).join("; ")}`;
    return out;
  }
  revalidatePath(publishPage(projectId));
  revalidatePath(page(projectId));
  const what = skip.length ? ` ${skip.length} left out, with their children.` : "";
  return { status: "success", message: `Publishing ${data.counts.total - data.counts.skipped} items to Jira.${what}` };
}

/** A project admin settles a held item: found in Jira under a key, or not sent. */
export async function settleItem(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const outcome = str(form, "outcome") as "found" | "not_sent";
  const values = { jira_key: str(form, "jira_key"), reason: str(form, "reason") };
  const api = await apiClient(publishPage(projectId));
  const { data, error, response } = await api.POST(
    "/v1/projects/{project_id}/breakdown/publish/{publish_run_id}/items/{item_ref}/settle",
    {
      params: {
        path: { project_id: projectId, publish_run_id: str(form, "run_id"), item_ref: str(form, "ref") },
        header: { "Idempotency-Key": str(form, "idempotency_key") },
      },
      body: { outcome, jira_key: outcome === "found" ? values.jira_key.trim().toUpperCase() || null : null, reason: values.reason },
    },
  );
  if (error || !data) return failed(error, response.status, values);
  revalidatePath(publishPage(projectId));
  return { status: "success", message: outcome === "found" ? "Recorded as done. Publishing goes on." : "It will be sent once. Publishing goes on." };
}

const tracePage = (projectId: string) => `/projects/${projectId}/breakdown/trace`;

/** Take Jira's value or keep ours for one field, naming the Jira value that was shown (INPROOM-50). */
export async function decideLink(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const choice = str(form, "choice") as "take" | "keep";
  const api = await apiClient(tracePage(projectId));
  const { data, error, response } = await api.POST("/v1/projects/{project_id}/breakdown/nodes/{node_id}/link/decisions", {
    params: {
      path: { project_id: projectId, node_id: str(form, "node_id") },
      header: { "If-Match": `"${str(form, "version")}"`, "Idempotency-Key": str(form, "idempotency_key") },
    },
    body: { choice, fields: { [str(form, "field")]: str(form, "seen") } },
  });
  if (error || !data) return failed(error, response.status);
  revalidatePath(tracePage(projectId));
  revalidatePath(page(projectId));
  return { status: "success", message: choice === "take" ? "Jira's value was taken." : "Ours is kept: the next review proposes it." };
}

/** Drop the link to an issue Jira confirms is gone; the next approved review creates a new one. */
export async function unlinkIssue(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const values = { reason: str(form, "reason") };
  const api = await apiClient(tracePage(projectId));
  const { data, error, response } = await api.POST("/v1/projects/{project_id}/breakdown/nodes/{node_id}/link/unlink", {
    params: {
      path: { project_id: projectId, node_id: str(form, "node_id") },
      header: { "If-Match": `"${str(form, "version")}"`, "Idempotency-Key": str(form, "idempotency_key") },
    },
    body: { reason: values.reason.trim() || null },
  });
  if (error || !data) return failed(error, response.status, values);
  revalidatePath(tracePage(projectId));
  revalidatePath(page(projectId));
  return { status: "success", message: "Unlinked. The next approved review creates a new issue." };
}

/** Remove an item with everything below it, exactly as listed on the page (INPROOM-344). */
export async function removeNode(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const values = { reason: str(form, "reason") };
  const api = await apiClient(page(projectId));
  const { data, error, response } = await api.POST("/v1/projects/{project_id}/breakdown/nodes/{node_id}/remove", {
    params: {
      path: { project_id: projectId, node_id: str(form, "node_id") },
      header: { "If-Match": `"${str(form, "version")}"`, "Idempotency-Key": str(form, "idempotency_key") },
    },
    body: { below: str(form, "below").split(" ").filter(Boolean), reason: values.reason.trim() || null },
  });
  if (error || !data) return failed(error, response.status, values);
  revalidatePath(tracePage(projectId));
  redirect(`${page(projectId)}?removed=${data.removed.length}`);
}

/** Compare every published item with Jira now. */
export async function checkTrace(_prev: FormState, form: FormData): Promise<FormState> {
  const projectId = str(form, "project_id");
  const api = await apiClient(tracePage(projectId));
  const { data, error, response } = await api.POST("/v1/projects/{project_id}/breakdown/trace/check", {
    params: { path: { project_id: projectId } },
  });
  if (error || !data) return failed(error, response.status);
  revalidatePath(tracePage(projectId));
  return { status: "success", message: data.queued ? "Asked for a check. The time above changes when it ends." : "Nothing of this breakdown is in Jira yet." };
}
