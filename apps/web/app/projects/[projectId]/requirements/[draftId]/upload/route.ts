import { NextResponse } from "next/server";

import { API_URL } from "@/lib/api";
import { requireAccessToken } from "@/lib/session";

/** INPROOM-307: uploads (several files, or one replacement) go from the browser to the API through here,
 * with the user's token, so server actions' body limit does not apply and the token never reaches the
 * browser. The API's answer (per-file results, or a problem) is passed back as it is. */
export async function POST(request: Request, { params }: { params: Promise<{ projectId: string; draftId: string }> }) {
  const { projectId, draftId } = await params;
  const token = await requireAccessToken(`/projects/${projectId}/requirements/${draftId}`);
  const form = await request.formData();
  const base = `${API_URL}/v1/projects/${encodeURIComponent(projectId)}/requirements/${encodeURIComponent(draftId)}/documents`;
  const documentId = form.get("document_id");
  const headers: Record<string, string> = { Authorization: `Bearer ${token}` };
  let url = base;
  const body = new FormData();
  if (typeof documentId === "string" && documentId) {
    url = `${base}/${encodeURIComponent(documentId)}`;
    headers["If-Match"] = `"${String(form.get("seq") ?? "")}"`;
    const file = form.get("file");
    if (file instanceof File) body.append("file", file, file.name);
  } else {
    for (const f of form.getAll("files")) if (f instanceof File) body.append("files", f, f.name);
    headers["Idempotency-Key"] = crypto.randomUUID();
  }
  let answer: Response;
  try {
    answer = await fetch(url, { method: documentId ? "PUT" : "POST", headers, body, cache: "no-store" });
  } catch {
    return NextResponse.json(
      { status: 503, code: "API_UNREACHABLE", title: "The INPROOM API did not answer", detail: "Try again in a moment." },
      { status: 503 },
    );
  }
  const json = await answer.json().catch(() => ({}));
  if (documentId && answer.ok) {
    const filename = String((form.get("file") as File | null)?.name ?? "the document");
    return NextResponse.json({ files: [{ filename, outcome: "added", document_id: documentId }] }, { status: 200 });
  }
  return NextResponse.json(json, { status: answer.status });
}
