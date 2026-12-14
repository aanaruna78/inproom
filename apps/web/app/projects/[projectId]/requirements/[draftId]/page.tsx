import Link from "next/link";
import { notFound } from "next/navigation";

import { addItem, addNote, analyze, approve, removeDocument, resolveFinding, reviewItem, saveDraft } from "@/app/requirements-actions";
import { FreshnessBanner } from "@/components/FreshnessBanner";
import { ProblemAlert } from "@/components/knowledge/ProblemAlert";
import { Choice, DraftText, Field, Form, Poll, Upload } from "@/components/requirements/Forms";
import { apiClient } from "@/lib/api";
import { read } from "@/lib/read";
import {
  ACTIVE,
  bytes,
  FINDING_LABEL,
  grouped,
  KIND_LABEL,
  nextStep,
  STATE_LABEL,
  type Analysis,
  type Citation,
  type DraftDocument,
} from "@/lib/requirements";

export const dynamic = "force-dynamic";

const KINDS = ["functional", "non_functional", "constraint", "assumption"];
const FINDINGS = Object.keys(FINDING_LABEL);

const HIDDEN_LABEL: Record<string, string> = {
  DELETED: "deleted",
  PURGED: "purged",
  SOURCE_DISABLED: "uploads are turned off in the project settings",
  CLASSIFICATION_EXCEEDS_PROJECT: "classified above this project's limit",
};
const WITHHELD = "Withheld: written from a source you can no longer see. Analyse again to use the current sources.";

/** A citation links to its exact place (INPROOM-312): the pinned document revision with the cited section
 * selected, or the typed paragraph of the draft revision it came from. */
function Cite({ c, source }: { c: Citation; source: string }) {
  if (c.withheld) return <li className="hint" data-testid="citation-withheld">Source not visible to you ({HIDDEN_LABEL[c.reason ?? ""] ?? c.reason ?? "withheld"}).</li>;
  if (c.kind === "text") {
    return (
      <li data-testid="citation">
        <Link href={`${source}?revision=${c.revision}&paragraph=${c.paragraph}#p-${c.paragraph}`}>
          Your text, paragraph {c.paragraph}
        </Link>{" "}
        (revision {c.revision}): <q>{c.quote}</q>
      </li>
    );
  }
  const anchor = c.anchor ?? "";
  const href = `${source}?document=${encodeURIComponent(c.document_id ?? "")}&seq=${c.seq}&anchor=${encodeURIComponent(anchor)}${anchor ? `#${encodeURIComponent(anchor)}` : ""}`;
  return (
    <li data-testid="citation">
      <Link href={href}>
        {c.filename}
        {c.heading ? ` · ${c.heading}` : ""}
        {c.page ? ` · page ${c.page}` : ""}
      </Link>{" "}
      (revision {c.seq}): <q>{c.quote}</q>
    </li>
  );
}

function DocumentRow({ d, ids, editable, uploadUrl }: { d: DraftDocument; ids: Record<string, string>; editable: boolean; uploadUrl: string }) {
  const parse =
    d.parse_status === "READY" ? "read" : d.parse_status === "FAILED" ? "could not be read" : d.parse_status === "PENDING" ? "being read…" : "not read yet";
  return (
    <li className="doc" data-testid="draft-document" aria-label={d.filename}>
      <div>
        <strong>{d.filename}</strong> <span className="hint">{d.media_type} · {bytes(d.size_bytes)} · revision {d.seq}</span>
      </div>
      <div className="hint">
        <span data-testid="scan-state">{d.scan === "clean" ? "Scanned clean" : "Not scanned (no scanner configured)"}</span>
        {" · "}
        <span data-testid="parse-state">{parse}</span>
        {d.status === "DELETED" && " · deleted from the project"}
      </div>
      {d.parse_error && (
        <p className="alert error" role="note" data-testid="parse-error">
          {d.parse_error.code}: {d.parse_error.message}. Replace the file with a readable copy, or remove it.
        </p>
      )}
      {editable && (
        <div className="doc-actions">
          <Upload url={uploadUrl} replace={{ documentId: d.document_id, seq: d.seq, filename: d.filename }} label={`Replace ${d.filename}`} testId={`replace-${d.seq}-${d.filename}`} />
          <Form action={removeDocument} testId="remove-document" submitLabel={`Remove ${d.filename}`} className="inline" hidden={{ ...ids, document_id: d.document_id, filename: d.filename }} />
        </div>
      )}
    </li>
  );
}

function Results({ a, ids, editable, projectId }: { a: Analysis; ids: Record<string, string>; editable: boolean; projectId: string }) {
  const at = { ...ids, analysis_id: a.id };
  const source = `/projects/${projectId}/requirements/${ids.draft_id}/source`;
  return (
    <>
      <section className="card" aria-labelledby="reqs" data-testid="requirements">
        <h2 id="reqs">What was understood ({a.requirements.length})</h2>
        {a.requirements.length === 0 && <p className="empty">No requirement could be cited from the draft. See the findings, add detail, then analyse again.</p>}
        {grouped(a.requirements, KINDS).map(([kind, rows]) => (
          <section key={kind} aria-labelledby={`k-${kind}`}>
            <h3 id={`k-${kind}`}>{KIND_LABEL[kind] ?? kind}</h3>
            <ol className="items">
              {rows.map((r) => (
                <li key={r.id} data-testid="requirement" data-review={r.review} aria-label={`Requirement ${r.n}`}>
                  <p>
                    <strong>{r.n}.</strong> {r.withheld ? <em data-testid="item-withheld">{WITHHELD}</em> : r.text}{" "}
                    <span className="chip">{r.source === "user" ? "added by hand" : `${r.confidence} confidence`}</span>{" "}
                    <span className="chip" data-testid="review-state">{r.review}</span>
                  </p>
                  {!r.withheld && r.text !== r.original_text && <p className="hint">Originally: {r.original_text}</p>}
                  {r.citations.length > 0 && <ul className="cites">{r.citations.map((c, i) => <Cite key={i} c={c} source={source} />)}</ul>}
                  {editable && (
                    <div className="review">
                      <Form action={reviewItem} testId="confirm" submitLabel={`Confirm ${r.n}`} className="inline" hidden={{ ...at, item_id: r.id, version: r.version, review: "confirmed" }} />
                      <Form action={reviewItem} testId="reject" submitLabel={`Reject ${r.n}`} className="inline" hidden={{ ...at, item_id: r.id, version: r.version, review: "rejected" }} />
                      {!r.withheld && <details>
                        <summary>Edit {r.n}</summary>
                        <Form action={reviewItem} testId="edit" submitLabel={`Save ${r.n}`} hidden={{ ...at, item_id: r.id, version: r.version, review: "edited" }}>
                          <Field name="text" label="New wording" rows={2} required maxLength={4000} fallback={r.text ?? ""} />
                        </Form>
                      </details>}
                    </div>
                  )}
                </li>
              ))}
            </ol>
          </section>
        ))}
        {editable && (
          <details>
            <summary>Add a requirement</summary>
            <Form action={addItem} testId="add-item" submitLabel="Add requirement" hidden={at}>
              <Field name="text" label="Requirement" rows={2} required maxLength={4000} />
              <Choice name="kind" label="Kind" options={KINDS.map((k) => [k, KIND_LABEL[k]])} fallback="functional" />
            </Form>
          </details>
        )}
      </section>
      <section className="card" aria-labelledby="findings" data-testid="findings">
        <h2 id="findings">To resolve ({a.findings.filter((f) => !f.resolved).length} open)</h2>
        {a.findings.length === 0 && <p className="empty">Nothing to resolve.</p>}
        {grouped(a.findings, FINDINGS).map(([kind, rows]) => (
          <section key={kind} aria-labelledby={`f-${kind}`}>
            <h3 id={`f-${kind}`}>{FINDING_LABEL[kind] ?? kind}</h3>
            <ul className="items">
              {rows.map((f) => (
                <li key={f.id} data-testid="finding" data-kind={f.kind} data-resolved={f.resolved}>
                  <p>{f.withheld ? <em data-testid="finding-withheld">{WITHHELD}</em> : f.detail}</p>
                  {f.citations.length > 0 && <ul className="cites">{f.citations.map((c, i) => <Cite key={i} c={c} source={source} />)}</ul>}
                  {f.resolved && <p className="hint">Resolved by {f.resolved_by}{f.resolution ? `: ${f.resolution}` : ""}</p>}
                  {editable && (
                    <Form action={resolveFinding} testId="resolve" submitLabel={f.resolved ? "Reopen" : "Mark resolved"} hidden={{ ...at, finding_id: f.id, version: f.version, resolved: String(!f.resolved) }}>
                      {!f.resolved && <Field name="note" label="Note (optional)" maxLength={4000} />}
                    </Form>
                  )}
                </li>
              ))}
            </ul>
          </section>
        ))}
      </section>
    </>
  );
}

/** One requirement draft (INPROOM-307): input, analysis, review, approval, history. */
export default async function DraftWorkspace({
  params,
  searchParams,
}: {
  params: Promise<{ projectId: string; draftId: string }>;
  searchParams: Promise<{ revision?: string }>;
}) {
  const { projectId, draftId } = await params;
  const { revision: shown } = await searchParams;
  const here = `/projects/${projectId}/requirements/${draftId}`;
  const api = await apiClient(here);
  const path = { params: { path: { project_id: projectId } } };
  const dpath = { params: { path: { project_id: projectId, draft_id: draftId } } };
  const [project, perms, sync, draft, analyses, revisions, notes] = await Promise.all([
    read(api.GET("/v1/projects/{project_id}", path)),
    read(api.GET("/v1/projects/{project_id}/permissions/me", path)),
    read(api.GET("/v1/projects/{project_id}/sources/sync-status", path)),
    read(api.GET("/v1/projects/{project_id}/requirements/{draft_id}", dpath)),
    read(api.GET("/v1/projects/{project_id}/requirements/{draft_id}/analyses", { params: { ...dpath.params, query: { latest: true } } })),
    read(api.GET("/v1/projects/{project_id}/requirements/{draft_id}/revisions", dpath)),
    read(api.GET("/v1/projects/{project_id}/requirements/{draft_id}/notes", dpath)),
  ]);
  if ([project, draft].some((r) => r.problem?.status === 404 || r.problem?.status === 422)) notFound();
  if (project.problem || draft.problem) {
    return (
      <main>
        <h1>Requirements</h1>
        <ProblemAlert what="Could not open the draft" problem={(project.problem ?? draft.problem)!} retry={here} />
      </main>
    );
  }
  const p = project.data;
  const d = draft.data;
  const can = (perm: string) => !!perms.data?.permissions.includes(perm);
  const archived = p.status === "ARCHIVED";
  const editable = can("project.requirements.edit") && !archived;
  const ids = { project_id: projectId, draft_id: draftId };
  const a = analyses.data?.items[0];
  const active = !!a && ACTIVE.includes(a.status);
  const baseline = d.status === "approved" ? await read(api.GET("/v1/projects/{project_id}/requirements/{draft_id}/baseline", dpath)) : null;
  const unhealthy = sync.data?.sources.find((s) => s.health !== "fresh");
  const old = shown ? revisions.data?.find((r) => String(r.n) === shown) : undefined;
  const missing: string[] = [];
  if (!a) missing.push("analyse the draft");
  else if (a.status !== "succeeded") missing.push(`the latest analysis is ${a.status}`);
  else if (a.stale) missing.push("the analysis is out of date: analyse again");
  else {
    const open = a.requirements.filter((r) => r.review === "proposed").length;
    if (open) missing.push(`review ${open} more requirement${open === 1 ? "" : "s"}`);
    if (!a.requirements.some((r) => r.review !== "rejected")) missing.push("keep at least one requirement");
  }
  const uploadUrl = `${here}/upload`;

  return (
    <main className="requirements">
      <Poll active={active || d.documents.some((x) => x.parse_status === "PENDING")} />
      <h1>
        {d.title} <span className="chip" data-testid="draft-status">{d.status}</span>
      </h1>
      <p className="crumbs">
        <Link href="/workspaces">Workspaces</Link> / <Link href={`/projects/${p.id}`}>{p.name}</Link> /{" "}
        <Link href={`/projects/${p.id}/requirements`}>Requirements</Link> / {d.title}
      </p>
      <p className="hint" data-testid="draft-facts">
        {p.mode === "MIGRATION" ? "Migration project" : "New project"} · revision {d.revision} · version {d.version} · last change by {d.updated_by}
      </p>
      {unhealthy && <FreshnessBanner health={unhealthy.health} dataAsOf={unhealthy.data_as_of} reason={`${unhealthy.kind} ${unhealthy.name}`} />}
      {archived && <p className="alert warning" role="status">The project is archived: this draft is read-only.</p>}

      <div className="grid">
        <div className="stack-col">
          <section className="card" aria-labelledby="input">
            <h2 id="input">Input</h2>
            {editable ? (
              <Form action={saveDraft} testId="save-draft" submitLabel="Save draft" hidden={{ ...ids, version: d.version }}>
                <Field name="title" label="Title" required maxLength={300} fallback={d.title} />
                <DraftText fallback={d.text} />
              </Form>
            ) : (
              <pre className="draft-text" data-testid="draft-text-readonly">{d.text || "No text."}</pre>
            )}
            <h3>Documents ({d.documents.length})</h3>
            {d.documents.length === 0 && <p className="empty">No documents yet.</p>}
            <ul className="docs">
              {d.documents.map((doc) => (
                <DocumentRow key={doc.document_id} d={doc} ids={ids} editable={editable} uploadUrl={uploadUrl} />
              ))}
            </ul>
            {editable && <Upload url={uploadUrl} label="Add documents" testId="upload" />}
          </section>

          <section className="card" aria-labelledby="analysis" data-testid="analysis">
            <h2 id="analysis">Analysis</h2>
            {analyses.problem && <ProblemAlert what="Could not read the analysis" problem={analyses.problem} retry={here} />}
            {a ? (
              <div role="status" aria-live="polite" data-testid="analysis-state" data-state={a.status}>
                <p>
                  {STATE_LABEL[a.status]} Revision {a.revision}
                  {a.model ? ` · model ${a.model}` : ""}
                </p>
                {a.status === "failed" && a.error && (
                  <p className="alert error" data-testid="analysis-error">
                    {String(a.error.code)}: {String(a.error.message ?? "")}. {nextStep(String(a.error.code))}
                  </p>
                )}
              </div>
            ) : (
              <p className="empty">Not analysed yet.</p>
            )}
            {a?.stale && (
              <p className="alert warning" role="status" data-testid="stale-banner">
                The draft or one of its documents changed after this analysis (revision {a.revision}). Analyse again before approving.
              </p>
            )}
            {editable && !active && (
              <Form action={analyze} testId="analyze" submitLabel={a ? "Analyse again" : "Analyse"} hidden={{ ...ids, revision: d.revision }} />
            )}
          </section>

          {a?.status === "succeeded" && <Results a={a} ids={ids} editable={editable && !a.stale} projectId={projectId} />}
        </div>

        <aside className="stack-col">
          <section className="card" aria-labelledby="approval" data-testid="approval">
            <h2 id="approval">Approval</h2>
            {baseline?.data ? (
              <div data-testid="baseline">
                <p className="alert success" role="status">
                  Approved by {baseline.data.approved_by}: {baseline.data.requirements.length} requirements, {baseline.data.open_questions.length} open questions carried forward.
                </p>
                {baseline.data.withheld && (
                  <p className="alert warning" role="note" data-testid="baseline-withheld">
                    Some approved entries cite sources you can no longer see, so their text is withheld. The approved record itself is unchanged.
                  </p>
                )}
                <p className="hint">Baseline SHA-256 <code>{baseline.data.sha256.slice(0, 16)}…</code> (revision {baseline.data.revision})</p>
                <p>
                  Next:{" "}
                  <Link href={`/projects/${p.id}/breakdown?baseline=${baseline.data.id}`} data-testid="breakdown-link">
                    break it down into Epics and Stories
                  </Link>
                  .
                </p>
              </div>
            ) : can("project.requirements.approve") ? (
              <>
                {missing.length > 0 && (
                  <ul className="hint" data-testid="approval-missing">
                    {missing.map((m) => <li key={m}>To approve: {m}.</li>)}
                  </ul>
                )}
                <Form action={approve} testId="approve" submitLabel="Approve requirements" disabled={missing.length > 0 || archived} hidden={{ ...ids, version: d.version }} />
              </>
            ) : (
              <p className="empty" data-testid="approval-not-yours">Product owners and project admins approve requirements.</p>
            )}
          </section>

          <section className="card" aria-labelledby="notes">
            <h2 id="notes">Notes</h2>
            {(notes.data ?? []).length === 0 && <p className="empty">No notes.</p>}
            <ul className="items">
              {(notes.data ?? []).map((n) => (
                <li key={n.id} data-testid="note">
                  {n.text} <span className="hint">— {n.author}</span>
                </li>
              ))}
            </ul>
            {editable && (
              <Form action={addNote} testId="add-note" submitLabel="Add note" hidden={ids}>
                <Field name="text" label="Note" rows={2} required maxLength={10000} />
              </Form>
            )}
          </section>

          <section className="card" aria-labelledby="history">
            <h2 id="history">History</h2>
            <ol className="items" data-testid="revisions">
              {(revisions.data ?? []).map((r) => (
                <li key={r.n}>
                  <Link href={`${here}?revision=${r.n}`}>Revision {r.n}</Link>{" "}
                  <span className="hint">{r.documents.length} document{r.documents.length === 1 ? "" : "s"} · {r.created_by}</span>
                </li>
              ))}
            </ol>
            {old && (
              <div data-testid="revision-view">
                <h3>Revision {old.n} (read-only)</h3>
                <pre className="draft-text">{old.text || "No text."}</pre>
                <ul>{old.documents.map((x) => <li key={x.document_id}>{x.filename} (revision {x.seq})</li>)}</ul>
              </div>
            )}
          </section>
        </aside>
      </div>
    </main>
  );
}
