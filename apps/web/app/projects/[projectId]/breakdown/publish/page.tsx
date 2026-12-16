import Link from "next/link";
import { notFound } from "next/navigation";

import { publishBreakdown, settleItem } from "@/app/breakdown-actions";
import { ProblemAlert } from "@/components/knowledge/ProblemAlert";
import { Field, Form, Poll } from "@/components/requirements/Forms";
import { PublishItems, type Row } from "@/components/requirements/PublishItems";
import { apiClient } from "@/lib/api";
import {
  ITEM_CODE,
  ITEM_STATE,
  RUN_STATUS,
  shownValue,
  VERSION_STATUS,
  type PublishItem,
  type PublishRun,
  type ReviewDetail,
  type ReviewItem,
} from "@/lib/breakdown";
import { read } from "@/lib/read";

export const dynamic = "force-dynamic";

/** INPROOM-333 / story INPROOM-49: publish the approved breakdown to Jira, item by item, parents first, and
 * follow the receipt. Every check runs before anything is written; a resume never sends a done item again. */

type Conflict = { approved_current?: unknown; live?: unknown; new?: unknown };

function parentLabel(item: ReviewItem | undefined, keys: Map<string, string | null>) {
  const p = ((item?.fields ?? {}) as Record<string, unknown>).parent as { key?: string; ref?: string } | undefined;
  if (p?.key) return p.key;
  if (p?.ref) return keys.get(p.ref) ?? `${p.ref} (created first)`;
  return "none";
}

function why(i: PublishItem | undefined): string | null {
  if (!i) return null;
  if (i.state === "waiting" && i.retry_at) return `${ITEM_CODE[i.code ?? ""] ?? "Waiting for Jira."} Next try at ${new Date(i.retry_at).toLocaleTimeString()}.`;
  if (i.code) return `${ITEM_CODE[i.code] ?? i.code}${i.reason ? ` (${i.reason})` : ""}`;
  return i.reason ?? null;
}

/** For each field: the value the approval saw, the live Jira value, and the approved new value. */
function ConflictTable({ item }: { item: PublishItem }) {
  const conflicts = ((item.details ?? {}) as { conflicts?: Record<string, Conflict> }).conflicts ?? {};
  return (
    <table data-testid="conflict" data-ref={item.ref}>
      <caption>
        {item.title} ({item.jira_key ?? item.ref}) changed in Jira after approval
        {"updated" in conflicts ? ". A person edited it after the approval saw it, so nothing was sent." : ""}
      </caption>
      <thead>
        <tr>
          <th scope="col">Field</th>
          <th scope="col">When approved</th>
          <th scope="col">In Jira now</th>
          <th scope="col">Approved new value</th>
        </tr>
      </thead>
      <tbody>
        {Object.entries(conflicts).map(([field, c]) => (
          <tr key={field} data-testid="conflict-field" data-field={field}>
            <th scope="row">{field === "updated" ? "Last changed in Jira" : field}</th>
            <td className="pre">{c.approved_current == null ? "empty" : shownValue(c.approved_current)}</td>
            <td className="pre">{c.live == null ? "empty" : shownValue(c.live)}</td>
            <td className="pre">{field === "updated" ? "" : shownValue(c.new)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

export default async function PublishPage({ params }: { params: Promise<{ projectId: string }> }) {
  const { projectId } = await params;
  const here = `/projects/${projectId}/breakdown/publish`;
  const api = await apiClient(here);
  const path = { params: { path: { project_id: projectId } } };
  const [project, perms, reviews, runs, members] = await Promise.all([
    read(api.GET("/v1/projects/{project_id}", path)),
    read(api.GET("/v1/projects/{project_id}/permissions/me", path)),
    read(api.GET("/v1/projects/{project_id}/breakdown/reviews", path)),
    read(api.GET("/v1/projects/{project_id}/breakdown/publish", path)),
    read(api.GET("/v1/projects/{project_id}/members", path)),
  ]);
  const names = new Map((members.data ?? []).map((m) => [m.user_id, m.display_name || m.email || m.user_id]));
  if (project.problem?.status === 404 || project.problem?.status === 422) notFound();
  if (project.problem || reviews.problem || runs.problem) {
    return (
      <main>
        <h1>Publish to Jira</h1>
        <ProblemAlert what="Could not open publishing" problem={(project.problem ?? reviews.problem ?? runs.problem)!} retry={here} />
      </main>
    );
  }
  const p = project.data;
  const can = (perm: string) => !!perms.data?.permissions.includes(perm);
  const publisher = can("project.requirements.approve") && p.status !== "ARCHIVED";
  const admin = can("project.settings.update") && p.status !== "ARCHIVED";
  const newest = reviews.data[0];
  const approved = reviews.data.find((r) => r.status === "approved");
  const detail = approved
    ? await read(api.GET("/v1/projects/{project_id}/breakdown/reviews/{review_id}", { params: { path: { project_id: projectId, review_id: approved.id } } }))
    : null;
  const d: ReviewDetail | undefined = detail?.data;
  const latestRun = approved ? runs.data.find((r) => r.review_id === approved.id) : undefined;
  const runDetail = latestRun
    ? await read(api.GET("/v1/projects/{project_id}/breakdown/publish/{publish_run_id}", { params: { path: { project_id: projectId, publish_run_id: latestRun.id } } }))
    : null;
  const run: PublishRun | undefined = runDetail?.data;
  const version = d?.versions.find((v) => v.submission === d.submission);
  const superseded = !!approved && !!newest && newest.id !== approved.id;
  const active = !!run && (run.status === "running" || run.status === "waiting");
  const byRef = new Map((run?.items ?? []).map((i) => [i.ref, i]));
  const keys = new Map((run?.items ?? []).map((i) => [i.ref, i.jira_key]));
  const rows: Row[] = (d?.items ?? []).map((item) => {
    const i = byRef.get(item.ref);
    const state = i?.state ?? "pending";
    return {
      ref: item.ref,
      parent_ref: i?.parent_ref ?? (((item.fields ?? {}) as Record<string, { ref?: string }>).parent?.ref ?? null),
      kind: item.kind,
      action: item.action,
      title: i?.title ?? item.title ?? item.ref,
      parent: parentLabel(item, keys),
      done: state === "done",
      skipped: state === "skipped",
      state,
      stateLabel: ITEM_STATE[state] ?? state,
      jira_key: i?.jira_key ?? (item.action !== "create" ? (item.key ?? null) : null),
      link: i?.link ?? null,
      code: i?.code ?? null,
      why: why(i),
    };
  });
  const candidates = rows.filter((r) => !r.done).map((r) => r.ref);
  const conflicts = (run?.items ?? []).filter((i) => i.state === "failed" && i.code === "JIRA_CONFLICT" && !i.withheld);
  const held = (run?.items ?? []).filter((i) => i.state === "held");
  const finished = run?.status === "finished" && run.counts.skipped === 0;
  const resume = !!run && !finished;
  const bound: Record<string, string | number> = d
    ? { project_id: projectId, review_id: d.id, submission: d.submission, proposal_sha256: d.proposal_sha256 }
    : { project_id: projectId };

  return (
    <main className="breakdown">
      <Poll active={active} />
      <h1>Publish to Jira</h1>
      <p className="crumbs">
        <Link href="/workspaces">Workspaces</Link> / <Link href={`/projects/${p.id}`}>{p.name}</Link> /{" "}
        <Link href={`/projects/${p.id}/breakdown`}>Breakdown</Link> / <Link href={`/projects/${p.id}/breakdown/review`}>Review</Link> / Publish
      </p>
      <p className="hint" data-testid="publish-facts">
        Publishing sends exactly the approved items to Jira, parents first, one at a time. Every check runs before anything is written, and an item already in Jira
        is never sent again.
      </p>

      {!approved && (
        <p className="card hint" data-testid="nothing-approved">
          Nothing is approved yet. <Link href={`/projects/${p.id}/breakdown/review`}>Submit the breakdown for approval</Link> first.
        </p>
      )}
      {detail?.problem && <ProblemAlert what="Could not open the approved review" problem={detail.problem} retry={here} />}
      {runDetail?.problem && <ProblemAlert what="Could not open the publish run" problem={runDetail.problem} retry={here} />}

      {d && version && (
        <div className="stack-col">
          <section className="card" aria-labelledby="approved" data-testid="approved-review">
            <h2 id="approved">Approved breakdown</h2>
            <p data-testid="approved-facts">
              Submission {d.submission} · {VERSION_STATUS[version.status] ?? version.status}
              {version.approvals.length ? ` · approved by ${version.approvals.map((a) => names.get(a) ?? a).join(", ")}` : ""} · {d.counts.create} to create · {d.counts.update} to update ·{" "}
              {d.counts.reuse} to reuse
            </p>
            {superseded && (
              <p className="alert warning" role="status" data-testid="superseded">
                A newer review of the breakdown exists: this approval no longer counts. Publish once the newer one is accepted.
              </p>
            )}
            {version.status !== "approved" && version.reasons.length > 0 && (
              <ul className="alert warning" data-testid="stale-reasons">
                {version.reasons.map((r, n) => (
                  <li key={n}>{r}</li>
                ))}
              </ul>
            )}
          </section>

          {run && (
            <section className="card" aria-labelledby="receipt" data-testid="receipt" data-status={run.status}>
              <h2 id="receipt">Receipt</h2>
              <p role="status" data-testid="run-status" data-status={run.status}>
                {RUN_STATUS[run.status] ?? run.status}
                {run.error ? `: ${run.error.message ?? run.error.code}` : ""}
              </p>
              <p data-testid="run-counts">
                {run.counts.created} created · {run.counts.updated} updated · {run.counts.reused} reused · {run.counts.skipped} skipped · {run.counts.failed} failed ·{" "}
                {run.counts.blocked} blocked · {run.counts.waiting} waiting · {run.counts.held} held · {run.counts.pending} not sent yet
              </p>
            </section>
          )}

          <section className="card" aria-labelledby="items" data-testid="items-card">
            <h2 id="items">Items</h2>
            {publisher ? (
              <Form
                action={publishBreakdown}
                testId="publish"
                submitLabel={resume ? "Resume publishing" : "Publish to Jira"}
                hidden={{ ...bound, candidates: candidates.join(",") }}
                disabled={active || superseded || finished || run?.status === "held"}
              >
                <p className="hint">Leave an item out to skip it; its children are left out too. Items already in Jira stay in.</p>
                <PublishItems rows={rows} editable={!active && !finished} />
              </Form>
            ) : (
              <>
                <p className="hint" data-testid="publish-why">
                  Project admins and product owners publish. You can follow the receipt.
                </p>
                <PublishItems rows={rows} editable={false} />
              </>
            )}
          </section>

          {conflicts.length > 0 && (
            <section className="card" aria-labelledby="conflicts" data-testid="conflicts">
              <h2 id="conflicts">Changed in Jira since approval</h2>
              <p className="hint">Nothing a person changed in Jira is overwritten. Edit the breakdown and submit it again, or skip the item.</p>
              {conflicts.map((c) => (
                <div key={c.ref} className="stack">
                  <ConflictTable item={c} />
                  <p>
                    <Link href={`/projects/${p.id}/breakdown`}>Edit and resubmit</Link>
                  </p>
                  {publisher && (
                    <Form
                      action={publishBreakdown}
                      testId={`skip-${c.ref}`}
                      submitLabel="Skip this item"
                      hidden={{ ...bound, skip_list: [...(run?.skip ?? []), c.ref].join(",") }}
                    />
                  )}
                </div>
              ))}
            </section>
          )}

          {held.length > 0 && (
            <section className="card" aria-labelledby="held" data-testid="held">
              <h2 id="held">Held: was it written?</h2>
              <p className="hint">
                Jira did not answer, and the item could not be found by its write key. Check Jira: if the issue is there, enter its key; if not, it is sent once more.
                Until then nothing else is sent.
              </p>
              {held.map((h) =>
                admin ? (
                  <div key={h.ref} className="stack" data-testid="held-item" data-ref={h.ref}>
                    <h3>{h.title}</h3>
                    <Form action={settleItem} testId={`found-${h.ref}`} submitLabel="Found in Jira" hidden={{ project_id: projectId, run_id: run!.id, ref: h.ref, outcome: "found" }}>
                      <Field name="jira_key" label="Issue key in Jira (for example ABC-12)" required maxLength={40} />
                      <Field name="reason" label="What you checked" required maxLength={500} />
                    </Form>
                    <Form action={settleItem} testId={`not-sent-${h.ref}`} submitLabel="Not in Jira: send it" hidden={{ project_id: projectId, run_id: run!.id, ref: h.ref, outcome: "not_sent" }}>
                      <Field name="reason" label="What you checked" required maxLength={500} />
                    </Form>
                  </div>
                ) : (
                  <p key={h.ref} className="hint" data-testid="held-item" data-ref={h.ref}>
                    {h.title}: a project admin checks Jira and settles it.
                  </p>
                ),
              )}
            </section>
          )}
        </div>
      )}
    </main>
  );
}
