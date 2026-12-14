import Link from "next/link";
import { notFound } from "next/navigation";

import { ProblemAlert } from "@/components/knowledge/ProblemAlert";
import { apiClient } from "@/lib/api";
import { read } from "@/lib/read";
import { paragraphs } from "@/lib/requirements";

export const dynamic = "force-dynamic";

type Section = { id: string; anchor: string; heading: string | null; path: string[]; page: number | null; text: string };

/** Where a requirement citation leads (INPROOM-312): the pinned document revision's parsed sections, or the
 * draft revision's typed paragraphs, with the cited one selected and scrolled to (`#anchor`). */
export default async function CitationSource({
  params,
  searchParams,
}: {
  params: Promise<{ projectId: string; draftId: string }>;
  searchParams: Promise<{ document?: string; seq?: string; anchor?: string; revision?: string; paragraph?: string }>;
}) {
  const { projectId, draftId } = await params;
  const q = await searchParams;
  const draftHref = `/projects/${projectId}/requirements/${draftId}`;
  const query = new URLSearchParams(Object.entries(q).filter((x): x is [string, string] => typeof x[1] === "string"));
  const api = await apiClient(`${draftHref}/source?${query}`);
  const draft = await read(api.GET("/v1/projects/{project_id}/requirements/{draft_id}", { params: { path: { project_id: projectId, draft_id: draftId } } }));
  if (draft.problem?.status === 404 || draft.problem?.status === 422) notFound();
  const crumbs = (
    <p className="crumbs">
      <Link href={`/projects/${projectId}/requirements`}>Requirements</Link> / <Link href={draftHref}>{draft.data?.title ?? "Draft"}</Link> / Cited source
    </p>
  );

  if (q.revision) {
    const n = Number(q.revision);
    const rev = await read(api.GET("/v1/projects/{project_id}/requirements/{draft_id}/revisions/{n}", { params: { path: { project_id: projectId, draft_id: draftId, n } } }));
    if (rev.problem) {
      return (
        <main className="requirements">
          <h1>Cited text</h1>
          {crumbs}
          <ProblemAlert what="Could not open the cited text" problem={rev.problem} retry={draftHref} />
        </main>
      );
    }
    const cited = Number(q.paragraph);
    return (
      <main className="requirements">
        <h1>Your text, revision {n}</h1>
        {crumbs}
        <ol className="source" data-testid="source-paragraphs">
          {paragraphs(rev.data.text).map((text, i) => (
            <li key={i} id={`p-${i + 1}`} className={i + 1 === cited ? "cited" : undefined} aria-current={i + 1 === cited ? "location" : undefined} data-testid="source-paragraph">
              <span className="hint">Paragraph {i + 1}{i + 1 === cited ? " (cited)" : ""}</span>
              <p>{text}</p>
            </li>
          ))}
        </ol>
      </main>
    );
  }

  if (!q.document || !q.seq) notFound();
  const doc = await read(
    api.GET("/v1/projects/{project_id}/content/{kind}/{source_id}/{external_id}/revisions/{seq}/document", {
      params: { path: { project_id: projectId, kind: "upload", source_id: projectId, external_id: q.document, seq: Number(q.seq) } },
    }),
  );
  if (doc.problem) {
    return (
      <main className="requirements">
        <h1>Cited document</h1>
        {crumbs}
        <ProblemAlert what="Could not open the cited document revision" problem={doc.problem} retry={draftHref} />
      </main>
    );
  }
  const sections = ((doc.data.document as { sections?: Section[] }).sections ?? []).filter((s) => s.text || s.heading);
  return (
    <main className="requirements">
      <h1>
        {(doc.data.document as { title?: string }).title || q.document}, revision {q.seq}
      </h1>
      {crumbs}
      {!sections.some((s) => s.anchor === q.anchor) && q.anchor && (
        <p className="alert warning" role="note">The cited section is not in this revision any more.</p>
      )}
      <ol className="source" data-testid="source-sections">
        {sections.map((s) => {
          const cited = s.anchor === q.anchor;
          return (
            <li key={s.id} id={s.anchor} className={cited ? "cited" : undefined} aria-current={cited ? "location" : undefined} data-testid="source-section" data-anchor={s.anchor}>
              <h2>
                {s.path.length > 0 ? s.path.join(" › ") : s.heading || "Untitled section"}
                {s.page ? <span className="hint"> · page {s.page}</span> : null}
                {cited ? <span className="chip">cited</span> : null}
              </h2>
              <p className="draft-text">{s.text}</p>
            </li>
          );
        })}
      </ol>
    </main>
  );
}
