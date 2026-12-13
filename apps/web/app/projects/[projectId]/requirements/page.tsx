import Link from "next/link";
import { notFound } from "next/navigation";

import { createDraft } from "@/app/requirements-actions";
import { ProblemAlert } from "@/components/knowledge/ProblemAlert";
import { DraftText, Field, Form } from "@/components/requirements/Forms";
import { apiClient } from "@/lib/api";
import { read } from "@/lib/read";

export const dynamic = "force-dynamic";

const STATUS: Record<string, string> = { draft: "Draft", analyzed: "Analysed", approved: "Approved" };

/** Requirements Gathering (INPROOM-307 / story INPROOM-46): the project's drafts, and a new one. */
export default async function Requirements({
  params,
  searchParams,
}: {
  params: Promise<{ projectId: string }>;
  searchParams: Promise<{ cursor?: string }>;
}) {
  const { projectId } = await params;
  const { cursor } = await searchParams;
  const api = await apiClient(`/projects/${projectId}/requirements`);
  const path = { params: { path: { project_id: projectId } } };
  const [project, perms, drafts] = await Promise.all([
    read(api.GET("/v1/projects/{project_id}", path)),
    read(api.GET("/v1/projects/{project_id}/permissions/me", path)),
    read(api.GET("/v1/projects/{project_id}/requirements", { params: { path: { project_id: projectId }, query: { limit: 25, cursor } } })),
  ]);
  if (project.problem?.status === 404 || project.problem?.status === 422) notFound();
  const here = `/projects/${projectId}/requirements`;
  if (project.problem) {
    return (
      <main>
        <h1>Requirements</h1>
        <ProblemAlert what="Could not open the project" problem={project.problem} retry={here} />
      </main>
    );
  }
  const p = project.data;
  const canEdit = !!perms.data?.permissions.includes("project.requirements.edit") && p.status !== "ARCHIVED";

  return (
    <main className="requirements">
      <h1>Requirements</h1>
      <p className="crumbs">
        <Link href="/workspaces">Workspaces</Link> / <Link href={`/projects/${p.id}`}>{p.name}</Link> / Requirements
      </p>
      <div className="grid">
        <section className="card" aria-labelledby="drafts">
          <h2 id="drafts">Drafts</h2>
          {drafts.problem ? (
            <ProblemAlert what="Could not list the drafts" problem={drafts.problem} retry={here} />
          ) : drafts.data.items.length === 0 ? (
            <p className="empty" data-testid="no-drafts">No drafts yet. Start one with what you know: text, documents, or both.</p>
          ) : (
            <table data-testid="drafts">
              <caption className="hint">Newest first</caption>
              <thead>
                <tr><th scope="col">Title</th><th scope="col">Status</th><th scope="col">Revision</th><th scope="col">Last change</th></tr>
              </thead>
              <tbody>
                {drafts.data.items.map((d) => (
                  <tr key={d.id}>
                    <td><Link href={`${here}/${d.id}`}>{d.title}</Link></td>
                    <td><span className="chip">{STATUS[d.status] ?? d.status}</span></td>
                    <td>{d.revision}</td>
                    <td>{new Date(d.updated_at).toLocaleString("en-GB", { timeZone: "UTC" })} UTC by {d.updated_by}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {drafts.data?.next_cursor && <p><Link href={`${here}?cursor=${encodeURIComponent(drafts.data.next_cursor)}`}>Older drafts</Link></p>}
        </section>
        <section className="card" aria-labelledby="new-draft">
          <h2 id="new-draft">New draft</h2>
          {canEdit ? (
            <Form action={createDraft} testId="new-draft-form" submitLabel="Create draft" hidden={{ project_id: projectId }}>
              <Field name="title" label="Title" required maxLength={300} />
              <DraftText />
              <p className="hint">Add documents on the next page.</p>
            </Form>
          ) : (
            <p className="empty" data-testid="read-only">
              {p.status === "ARCHIVED" ? "The project is archived: drafts are read-only." : "You can read drafts here. Contributors (developers, tech leads, product owners and project admins) create and edit them."}
            </p>
          )}
        </section>
      </div>
    </main>
  );
}
