import Link from "next/link";
import { notFound } from "next/navigation";

import { decideReview, submitReview } from "@/app/breakdown-actions";
import { ProblemAlert } from "@/components/knowledge/ProblemAlert";
import { Field, Form } from "@/components/requirements/Forms";
import { apiClient } from "@/lib/api";
import {
  BLOCKER_LABEL,
  DIFF_STATE,
  KIND_LABEL,
  nextStep,
  REVIEW_STATUS,
  shownValue,
  VERSION_STATUS,
  type ItemDiff,
  type ReviewDetail,
  type ReviewItem,
  type ReviewSummary,
} from "@/lib/breakdown";
import { read } from "@/lib/read";

export const dynamic = "force-dynamic";

/** INPROOM-326 / story INPROOM-48: submit the breakdown for approval as the exact Jira changes it would cause,
 * review them, and decide. Nothing is written to Jira here. */

type Change = { field: string; before?: unknown; after?: unknown };

function parentOf(item: ReviewItem) {
  const p = (item.fields ?? {}).parent as { key?: string; ref?: string } | undefined;
  return p?.key ?? (p?.ref ? `${p.ref} (created first)` : "none");
}

/** One item's exact Jira body: the create fields, the update fields as current and new, or nothing to send. */
function Payload({ item }: { item: ReviewItem }) {
  if (item.withheld) return <p className="hint">Withheld: {item.withheld_reason}</p>;
  if (item.action === "reuse") return <p className="hint">Nothing is sent: it reuses {item.key}.</p>;
  const fields = item.fields ?? {};
  if (item.action === "update") {
    return (
      <table data-testid="payload-update">
        <caption className="visually-hidden">Fields that change in {item.key}</caption>
        <thead>
          <tr>
            <th scope="col">Field</th>
            <th scope="col">Now in Jira</th>
            <th scope="col">New</th>
          </tr>
        </thead>
        <tbody>
          {Object.entries(fields).map(([k, v]) => {
            const cn = v as { current?: unknown; new?: unknown; current_empty?: boolean };
            return (
              <tr key={k}>
                <th scope="row">{k}</th>
                <td className="pre">{cn.current == null ? (cn.current_empty ? "empty" : "not known") : shownValue(cn.current)}</td>
                <td className="pre">{shownValue(cn.new)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    );
  }
  return (
    <dl data-testid="payload-create">
      {Object.entries(fields).map(([k, v]) => (
        <div key={k}>
          <dt>{k}</dt>
          <dd className="pre">{shownValue(v)}</dd>
        </div>
      ))}
    </dl>
  );
}

function Changes({ changes }: { changes: Change[] }) {
  return (
    <ul>
      {changes.map((c) => (
        <li key={c.field} data-testid="diff-field" data-field={c.field}>
          <strong>{c.field}</strong>: <span className="pre">{shownValue(c.before)}</span> → <span className="pre">{shownValue(c.after)}</span>
        </li>
      ))}
    </ul>
  );
}

/** Changed, added and removed items first; unchanged ones collapsed. */
function Diff({ id, title, items, counts, empty }: { id: string; title: string; items: ItemDiff[]; counts: Record<string, number>; empty: string }) {
  const moved = items.filter((i) => i.state !== "unchanged");
  const same = items.filter((i) => i.state === "unchanged");
  return (
    <section aria-labelledby={id} data-testid={id}>
      <h3 id={id}>{title}</h3>
      <p data-testid={`${id}-counts`}>
        {Object.entries(DIFF_STATE)
          .filter(([k]) => counts[k])
          .map(([k, label]) => `${counts[k]} ${label.toLowerCase()}`)
          .join(" · ") || empty}
      </p>
      {moved.length > 0 && (
        <ul>
          {moved.map((i) => (
            <li key={i.ref} data-testid="diff-item" data-state={i.state} data-ref={i.ref}>
              <span className="chip">{DIFF_STATE[i.state]}</span> {KIND_LABEL[i.kind]} {i.ref}: {i.title ?? "withheld"}
              {i.withheld_reason && <span className="hint"> ({i.withheld_reason})</span>}
              {i.changes.length > 0 && <Changes changes={i.changes as Change[]} />}
            </li>
          ))}
        </ul>
      )}
      {same.length > 0 && (
        <details>
          <summary>{same.length} unchanged</summary>
          <ul>
            {same.map((i) => (
              <li key={i.ref}>
                {KIND_LABEL[i.kind]} {i.ref}: {i.title}
              </li>
            ))}
          </ul>
        </details>
      )}
    </section>
  );
}

type Req = { n: number; kind: string; text: string };

function RequirementDiffs({ diffs }: { diffs: ReviewDetail["requirement_diff"] }) {
  if (!diffs.length) return <p className="hint">The requirements it cites have not changed.</p>;
  return (
    <>
      {diffs.map((d) => (
        <div key={`${d.baseline_id}-${d.against}`} data-testid="requirement-diff" data-against={d.against}>
          <p>
            {d.against === "newer_revision"
              ? `A newer approved baseline exists: revision ${d.against_revision} (this submission cites ${d.revision}).`
              : `Revision ${d.revision}, compared with revision ${d.against_revision} that the last approval cited.`}
          </p>
          <ul>
            {(d.added as Req[]).map((r) => (
              <li key={`a${r.n}`}>
                <span className="chip">Added</span> {r.n}. {r.text}
              </li>
            ))}
            {(d.removed as Req[]).map((r) => (
              <li key={`r${r.n}`}>
                <span className="chip">Removed</span> {r.n}. {r.text}
              </li>
            ))}
            {(d.changed as { n: number; before: Req; after: Req }[]).map((c) => (
              <li key={`c${c.n}`}>
                <span className="chip">Changed</span> {c.n}. {c.before.text} → {c.after.text}
              </li>
            ))}
            {(d.withheld as { n: number; reason: string }[]).map((w) => (
              <li key={`w${w.n}`} className="hint">
                Requirement {w.n} withheld: {w.reason}
              </li>
            ))}
          </ul>
        </div>
      ))}
    </>
  );
}

export default async function ReviewPage({
  params,
  searchParams,
}: {
  params: Promise<{ projectId: string }>;
  searchParams: Promise<{ review?: string; version?: string }>;
}) {
  const { projectId } = await params;
  const { review: wanted, version } = await searchParams;
  const here = `/projects/${projectId}/breakdown/review`;
  const api = await apiClient(here);
  const path = { params: { path: { project_id: projectId } } };
  const [project, perms, me, plan, list, members] = await Promise.all([
    read(api.GET("/v1/projects/{project_id}", path)),
    read(api.GET("/v1/projects/{project_id}/permissions/me", path)),
    read(api.GET("/v1/me")),
    read(api.GET("/v1/projects/{project_id}/breakdown/plan", path)),
    read(api.GET("/v1/projects/{project_id}/breakdown/reviews", path)),
    read(api.GET("/v1/projects/{project_id}/members", path)),
  ]);
  // People by name where the member list knows them (a tenant admin acting without a membership stays an id).
  const names = new Map((members.data ?? []).map((m) => [m.user_id, m.display_name || m.email || m.user_id]));
  const who = (id: string) => (id === me.data?.user_id ? "you" : (names.get(id) ?? id));
  if (project.problem?.status === 404 || project.problem?.status === 422) notFound();
  if (project.problem || list.problem) {
    return (
      <main>
        <h1>Breakdown review</h1>
        <ProblemAlert what="Could not open the breakdown review" problem={(project.problem ?? list.problem)!} retry={here} />
      </main>
    );
  }
  const p = project.data;
  const reviews: ReviewSummary[] = list.data;
  const can = (perm: string) => !!perms.data?.permissions.includes(perm);
  const editable = can("project.requirements.edit") && p.status !== "ARCHIVED";
  const approver = can("project.requirements.approve") && p.status !== "ARCHIVED";
  const locked = reviews.find((r) => r.awaiting_decision);
  const chosenId = wanted ?? reviews[0]?.id;
  const detail = chosenId
    ? await read(
        api.GET("/v1/projects/{project_id}/breakdown/reviews/{review_id}", {
          params: { path: { project_id: projectId, review_id: chosenId }, query: version ? { version: Number(version) } : {} },
        }),
      )
    : null;
  const d: ReviewDetail | undefined = detail?.data;
  const current = d?.versions.find((v) => v.submission === d.selected);
  const latest = d ? d.selected === d.versions.length : false;
  const mine = !!d && !!me.data && current?.submitted_by === me.data.user_id;
  const decidable = !!d && d.status === "in_review" && latest && !!locked && locked.id === d.id;
  const ids = { project_id: projectId };
  const bound = d ? { ...ids, review_id: d.id, submission: d.submission, proposal_version: d.proposal_version, proposal_sha256: d.selected_sha256 } : ids;
  const settled: Record<string, string> = {
    changes_requested: "Changes were requested: the contributor edits the breakdown and submits it again.",
    approved: "Approved. Publishing to Jira checks again that the approval still holds.",
    rejected: "Rejected. The breakdown can be edited and submitted as a new review.",
  };
  const why = d && !decidable
    ? (settled[d.status] ?? (latest ? "Nothing in this review waits for a decision." : "An earlier submission: decide on the latest one."))
    : !approver
      ? "Only project admins and product owners decide."
      : mine
        ? "You submitted this version: another project admin or product owner decides it."
        : null;

  return (
    <main className="breakdown">
      <h1>Breakdown review</h1>
      <p className="crumbs">
        <Link href="/workspaces">Workspaces</Link> / <Link href={`/projects/${p.id}`}>{p.name}</Link> /{" "}
        <Link href={`/projects/${p.id}/breakdown`}>Breakdown</Link> / Review
      </p>
      {reviews[0]?.status === "approved" && (
        <p data-testid="publish-link">
          <Link href={`/projects/${p.id}/breakdown/publish`}>Publish the approved breakdown to Jira</Link>
        </p>
      )}
      <p className="hint" data-testid="review-facts">
        Approvers see exactly what publishing would send to Jira. Nothing is written to Jira here.
      </p>

      <div className="grid">
        <div className="stack-col">
          <section className="card" aria-labelledby="submit" data-testid="submit-card">
            <h2 id="submit">Submit for approval</h2>
            {plan.data && (
              <p data-testid="submit-counts">
                {plan.data.counts.create ?? 0} to create · {plan.data.counts.update ?? 0} to update · {plan.data.counts.reuse ?? 0} to reuse
              </p>
            )}
            {locked ? (
              <p className="alert warning" role="status" data-testid="locked-notice">
                Submission {locked.submission} is in review: the breakdown is locked until it is decided.
              </p>
            ) : plan.data && !plan.data.ready ? (
              <>
                <p className="alert warning" role="status">
                  Not ready to submit. {nextStep("PLAN_BLOCKED")}
                </p>
                <ul data-testid="submit-blockers">
                  {[...plan.data.blockers, ...plan.data.items.flatMap((i) => i.blockers)].slice(0, 20).map((b, n) => (
                    <li key={n} data-code={b.code}>
                      <strong>{BLOCKER_LABEL[b.code] ?? b.code}.</strong> {b.detail}
                    </li>
                  ))}
                </ul>
              </>
            ) : null}
            {editable ? (
              <Form action={submitReview} testId="submit-review" submitLabel="Submit for approval" hidden={ids} disabled={!!locked || !plan.data?.ready} />
            ) : (
              <p className="hint">Contributors submit the breakdown.</p>
            )}
          </section>

          {reviews.length > 1 && (
            <section className="card" aria-labelledby="reviews">
              <h2 id="reviews">Reviews</h2>
              <ul data-testid="review-list">
                {reviews.map((r) => (
                  <li key={r.id}>
                    <Link href={`${here}?review=${r.id}`} aria-current={r.id === chosenId ? "true" : undefined}>
                      {REVIEW_STATUS[r.status]}: submission {r.submission} by {who(r.submitted_by)}
                    </Link>
                  </li>
                ))}
              </ul>
            </section>
          )}

          {d && (
            <section className="card" aria-labelledby="history" data-testid="history">
              <h2 id="history">Versions</h2>
              <ol>
                {d.versions.map((v) => (
                  <li key={v.submission} data-testid="history-version" data-status={v.status}>
                    <Link href={`${here}?review=${d.id}&version=${v.submission}`} aria-current={v.submission === d.selected ? "true" : undefined}>
                      Submission {v.submission}
                    </Link>
                    : {VERSION_STATUS[v.status]} · by {who(v.submitted_by)}
                    {v.votes.map((vote, n) => (
                      <div key={n} className="hint">
                        {who(vote.voter)} {vote.decision === "approve" ? "approved" : "did not approve"}
                        {vote.comment ? `: “${vote.comment}”` : ""}
                      </div>
                    ))}
                  </li>
                ))}
              </ol>
            </section>
          )}
        </div>

        <div className="stack-col">
          {!chosenId && <p className="hint card">Nothing has been submitted yet.</p>}
          {detail?.problem && <ProblemAlert what="Could not open the review" problem={detail.problem} retry={here} />}
          {d && current && (
            <section className="card" aria-labelledby="version" data-testid="review" data-status={d.status}>
              <h2 id="version">
                Submission {d.selected}: {VERSION_STATUS[current.status]}
              </h2>
              <p data-testid="review-status" data-status={current.status}>
                Review {REVIEW_STATUS[d.status].toLowerCase()} · submitted by {who(current.submitted_by)}
                {current.approvals.length ? ` · approved by ${current.approvals.map(who).join(", ")}` : ""}
              </p>
              {current.reasons.length > 0 && current.status !== "pending" && (
                <ul className="alert warning" data-testid="review-reasons">
                  {current.reasons.map((r, n) => (
                    <li key={n}>{r}</li>
                  ))}
                </ul>
              )}
              <p data-testid="review-counts">
                {d.counts.create} to create · {d.counts.update} to update · {d.counts.reuse} to reuse · {d.counts.fields_changed} fields
              </p>

              <h3>Jira changes</h3>
              <table data-testid="payload-items">
                <caption className="visually-hidden">What publishing would do per item</caption>
                <thead>
                  <tr>
                    <th scope="col">Item</th>
                    <th scope="col">Action</th>
                    <th scope="col">Jira type</th>
                    <th scope="col">Parent</th>
                  </tr>
                </thead>
                <tbody>
                  {d.items.map((i) => (
                    <tr key={i.ref} data-testid="payload-item" data-action={i.action} data-ref={i.ref}>
                      <td>
                        <details>
                          <summary>
                            {KIND_LABEL[i.kind]} {i.ref}: {i.title}
                          </summary>
                          <Payload item={i} />
                        </details>
                      </td>
                      <td>
                        {i.action}
                        {i.key ? ` ${i.key}` : ""}
                      </td>
                      <td>{i.issue_type ?? (i.action === "create" ? "unknown" : "existing")}</td>
                      <td>{parentOf(i)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>

              {d.diff_since_previous && (
                <Diff
                  id="diff-previous"
                  title={`Since submission ${d.diff_since_previous.previous_submission}`}
                  items={d.diff_since_previous.items}
                  counts={d.diff_since_previous.counts}
                  empty="No changes."
                />
              )}
              <Diff
                id="diff-approved"
                title={d.diff_since_approved.approved_review_id ? "Since the last approved breakdown" : "Since the last approval (none yet: everything is new)"}
                items={d.diff_since_approved.items}
                counts={d.diff_since_approved.counts}
                empty="No changes."
              />
              <section aria-labelledby="requirements" data-testid="requirement-diffs">
                <h3 id="requirements">Requirements</h3>
                <RequirementDiffs diffs={d.requirement_diff} />
              </section>
              {d.comments.length > 0 && (
                <section aria-labelledby="comments" data-testid="comments">
                  <h3 id="comments">Comments</h3>
                  <ul>
                    {d.comments.map((c) => (
                      <li key={c.id} data-testid="comment" data-ref={c.ref}>
                        <strong>{c.ref}</strong> (submission {c.submission}, {who(c.author)}): {c.withheld ? <span className="hint">withheld</span> : c.text}
                      </li>
                    ))}
                  </ul>
                </section>
              )}
            </section>
          )}

          {d && current && (
            <section className="card" aria-labelledby="decide" data-testid="decide-card">
              <h2 id="decide">Decide</h2>
              {why ? (
                <p className="hint" data-testid="decide-why">
                  {why}
                </p>
              ) : (
                <>
                  <Form action={decideReview} testId="accept" submitLabel={`Accept submission ${d.selected}`} hidden={{ ...bound, decision: "accept" }} />
                  <Form action={decideReview} testId="request-changes" submitLabel="Request changes" hidden={{ ...bound, decision: "request_changes" }}>
                    <Field name="note" label="What needs to change (required)" rows={3} required maxLength={2000} />
                    <details>
                      <summary>Comment on items (optional)</summary>
                      {d.items
                        .filter((i) => !i.withheld)
                        .map((i) => (
                          <Field key={i.ref} name={`comment:${i.ref}`} label={`${KIND_LABEL[i.kind]} ${i.ref}: ${i.title}`} rows={2} maxLength={2000} />
                        ))}
                    </details>
                  </Form>
                  <Form action={decideReview} testId="reject" submitLabel="Reject" hidden={{ ...bound, decision: "reject" }} danger>
                    <Field name="note" label="Why it is rejected (required)" rows={2} required maxLength={2000} />
                  </Form>
                </>
              )}
            </section>
          )}
        </div>
      </div>
    </main>
  );
}
