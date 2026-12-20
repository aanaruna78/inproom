import Link from "next/link";
import { notFound } from "next/navigation";

import { checkTrace, decideLink, unlinkIssue } from "@/app/breakdown-actions";
import { ProblemAlert } from "@/components/knowledge/ProblemAlert";
import { Field, Form, Poll } from "@/components/requirements/Forms";
import { apiClient } from "@/lib/api";
import {
  GAP_LABEL,
  KIND_LABEL,
  LINK_ATTENTION,
  LINK_STATE,
  linkField,
  linkValue,
  type Trace,
  type TraceNode,
  type TraceRequirement,
} from "@/lib/breakdown";
import { read } from "@/lib/read";

export const dynamic = "force-dynamic";

/** INPROOM-342 / story INPROOM-50: from a requirement's source passage to its Jira issues and back, with the
 * gaps, and what people changed in Jira for a contributor to settle. Nothing on this page writes to Jira. */

type Search = { requirement?: string; jira_key?: string; state?: string; cursor?: string };
const FILTERS = { ...LINK_STATE, ...GAP_LABEL };

function Issue({ node, projectId }: { node: TraceNode; projectId: string }) {
  const state = node.link?.state;
  return (
    <>
      {node.jira_key ? (
        node.jira_url ? (
          <a href={node.jira_url} data-testid="issue-key">
            {node.jira_key}
          </a>
        ) : (
          <span data-testid="issue-key">{node.jira_key}</span>
        )
      ) : (
        <span className="hint">not in Jira</span>
      )}{" "}
      {state && (
        <span className={`chip ${LINK_ATTENTION.includes(state) ? "warning" : "info"}`} data-testid="link-state" data-state={state}>
          {LINK_STATE[state]}
        </span>
      )}
      {node.link?.status && <span className="hint"> Jira status: {node.link.status}</span>}
      {node.approved_by && (
        <span className="hint">
          {" "}
          <Link href={`/projects/${projectId}/breakdown/review?review=${node.approved_by.review_id}`}>Approved in submission {node.approved_by.submission}</Link>
        </span>
      )}
    </>
  );
}

function NodeRow({ node, projectId }: { node: TraceNode; projectId: string }) {
  return (
    <li data-testid="trace-node" data-kind={node.kind}>
      <span className="chip">{KIND_LABEL[node.kind]}</span>{" "}
      <Link href={`/projects/${projectId}/breakdown?node=${node.id}`}>{node.title}</Link> <Issue node={node} projectId={projectId} />
      {node.withheld && <span className="hint"> {node.withheld_reason}</span>}
    </li>
  );
}

/** The passage a requirement was written from, opening at it in the draft's source view. */
function Cite({ c, projectId }: { c: TraceRequirement["citations"][number]; projectId: string }) {
  const at = c.kind === "text" ? `p-${c.paragraph}` : (c.anchor ?? "");
  const query: Record<string, string> =
    c.kind === "text"
      ? { revision: String(c.cited_revision), paragraph: String(c.paragraph) }
      : { document: c.document_id ?? "", seq: String(c.cited_revision), anchor: at };
  return (
    <li>
      <Link href={`/projects/${projectId}/requirements/${c.draft_id}/source?${new URLSearchParams(query)}${at ? `#${encodeURIComponent(at)}` : ""}`}>
        {c.kind === "text" ? `Typed text, paragraph ${c.paragraph}` : [c.title, c.heading, c.page && `page ${c.page}`].filter(Boolean).join(" · ")}
      </Link>{" "}
      (revision {c.cited_revision}): <q>{c.quote}</q>{" "}
      {c.changed && (
        <span className="chip warning" data-testid="source-changed">
          {c.current_revision ? `Replaced by revision ${c.current_revision}` : "No longer available"}
        </span>
      )}
    </li>
  );
}

function Requirement({ r, nodes, projectId }: { r: TraceRequirement; nodes: Map<string, TraceNode>; projectId: string }) {
  const mine = r.node_ids.map((id) => nodes.get(id)).filter((n): n is TraceNode => !!n);
  return (
    <li className="card" data-testid="trace-requirement" data-n={r.requirement_n}>
      <h3>Requirement {r.requirement_n}</h3>
      {r.withheld ? (
        <p className="hint" data-testid="requirement-withheld">
          Withheld: {r.reason}
        </p>
      ) : (
        <p>{r.text}</p>
      )}
      {r.citations.length > 0 && <p className="hint">Written from</p>}
      {r.citations.length > 0 && (
        <ul className="cites" data-testid="citations">
          {r.citations.map((c, i) => (
            <Cite key={i} c={c} projectId={projectId} />
          ))}
        </ul>
      )}
      {mine.length > 0 && <p className="hint">Became</p>}
      {mine.length > 0 ? (
        <ul>
          {mine.map((n) => (
            <NodeRow key={n.id} node={n} projectId={projectId} />
          ))}
        </ul>
      ) : (
        <p className="hint">No Epic, Story or Subtask was written from it.</p>
      )}
    </li>
  );
}

/** What a person changed in Jira, and what a contributor can do about it. */
function Change({ node, projectId, editable }: { node: TraceNode; projectId: string; editable: boolean }) {
  const link = node.link!;
  const bound = { project_id: projectId, node_id: node.id, version: node.version };
  const heading = `change-${node.id}`;
  return (
    <section aria-labelledby={heading} data-testid="link-change" data-state={link.state}>
      <h3 id={heading}>
        {KIND_LABEL[node.kind]} {node.title} ({link.jira_key}): {LINK_STATE[link.state].replace(/^./, (c) => c.toLowerCase())}
      </h3>
      {link.withheld && <p className="hint">Its values are withheld: {link.reason}</p>}
      {!link.withheld && link.state === "moved" && (
        <p>{link.moved_to ? `Jira now has it as ${link.moved_to}. INPROOM does not follow it.` : "Jira has it under another key."}</p>
      )}
      {!link.withheld && link.state === "missing" && <p>{link.reason}.</p>}
      {link.differences.map((d) => (
        <div key={d.field} className="stack" data-testid="difference" data-field={d.field}>
          <table>
            <caption>{linkField(d.field)}</caption>
            <thead>
              <tr>
                <th scope="col">Published from INPROOM</th>
                <th scope="col">In Jira now</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <td className="pre" data-testid="ours">
                  {linkValue(d.published)}
                </td>
                <td className="pre" data-testid="theirs">
                  {linkValue(d.jira)}
                </td>
              </tr>
            </tbody>
          </table>
          <div className="row">
            {editable && d.choices.includes("take") && (
              <Form action={decideLink} testId={`take-${d.field}`} submitLabel="Take Jira's value" hidden={{ ...bound, field: d.field, seen: d.seen_sha256, choice: "take" }} />
            )}
            {editable && d.choices.includes("keep") && (
              <Form action={decideLink} testId={`keep-${d.field}`} submitLabel="Keep ours" hidden={{ ...bound, field: d.field, seen: d.seen_sha256, choice: "keep" }} />
            )}
          </div>
          {d.choices.length === 0 && (
            <p className="hint">
              {d.field === "issuetype" ? "Change the issue type back in Jira, then check again." : "It was matched to an existing issue: scan Jira and match it again."}
            </p>
          )}
        </div>
      ))}
      {editable && !link.withheld && (link.state === "missing" || link.state === "moved") && (
        <Form action={unlinkIssue} testId="unlink" submitLabel="Unlink" hidden={bound} danger>
          <p className="hint">Jira is asked again first. The next approved review then creates a new issue.</p>
          <Field name="reason" label="Reason (optional)" maxLength={2000} />
        </Form>
      )}
      {editable && !link.withheld && (link.state === "missing" || link.state === "moved") && (
        <p data-testid="remove-link">
          Not needed any more? <Link href={`/projects/${projectId}/breakdown?node=${node.id}#remove`}>Remove the item</Link> instead.
        </p>
      )}
    </section>
  );
}

export default async function TracePage({ params, searchParams }: { params: Promise<{ projectId: string }>; searchParams: Promise<Search> }) {
  const { projectId } = await params;
  const asked = await searchParams;
  const here = `/projects/${projectId}/breakdown/trace`;
  const n = Number(asked.requirement);
  const filters = {
    ...(Number.isInteger(n) && n > 0 ? { requirement: n } : {}),
    ...(asked.jira_key?.trim() ? { jira_key: asked.jira_key.trim() } : {}),
    ...(asked.state && asked.state in FILTERS ? { state: asked.state as keyof typeof FILTERS } : {}),
  };
  const api = await apiClient(here);
  const path = { path: { project_id: projectId } };
  const [project, perms, trace, reviews] = await Promise.all([
    read(api.GET("/v1/projects/{project_id}", { params: path })),
    read(api.GET("/v1/projects/{project_id}/permissions/me", { params: path })),
    read(api.GET("/v1/projects/{project_id}/breakdown/trace", { params: { ...path, query: { ...filters, cursor: asked.cursor } as never } })),
    read(api.GET("/v1/projects/{project_id}/breakdown/reviews", { params: path })),
  ]);
  if (project.problem?.status === 404 || project.problem?.status === 422) notFound();
  if (project.problem || trace.problem) {
    return (
      <main>
        <h1>Traceability</h1>
        <ProblemAlert what="Could not open the trace" problem={(project.problem ?? trace.problem)!} retry={here} />
      </main>
    );
  }
  const p = project.data;
  const t: Trace = trace.data;
  const contributor = !!perms.data?.permissions.includes("project.requirements.edit") && p.status !== "ARCHIVED";
  const inReview = (reviews.data ?? []).some((r) => r.awaiting_decision);
  const nodes = new Map(t.nodes.map((x) => [x.id, x]));
  const attention = [...t.nodes, ...t.without_requirement].filter((x) => x.link && LINK_ATTENTION.includes(x.link.state));
  const query = (extra: Record<string, string>) =>
    `${here}?${new URLSearchParams({ ...Object.fromEntries(Object.entries(filters).map(([k, v]) => [k, String(v)])), ...extra})}`;
  const gaps: [string, Trace["coverage"]["without_node"]][] = [
    ["no_node", t.coverage.without_node],
    ["not_published", t.coverage.not_published],
  ];

  return (
    <main className="breakdown">
      <Poll active={t.checking} />
      <h1>Traceability</h1>
      <p className="crumbs">
        <Link href="/workspaces">Workspaces</Link> / <Link href={`/projects/${p.id}`}>{p.name}</Link> / <Link href={`/projects/${p.id}/breakdown`}>Breakdown</Link> /
        Traceability
      </p>
      <p className="hint">From each approved requirement to the Jira issues it became, and back. Nothing here writes to Jira.</p>

      <div className="stack-col">
        <section className="card" aria-labelledby="sync" data-testid="sync">
          <h2 id="sync">Jira issues</h2>
          <p role="status" data-testid="checked" data-checking={t.checking}>
            {t.checking ? "Checking with Jira…" : t.checked_at ? `Every issue was checked since ${new Date(t.checked_at).toLocaleString("en-GB")}.` : "Not every issue has been checked yet."}
          </p>
          <ul className="links" data-testid="states">
            {Object.entries(t.states).map(([state, count]) => (
              <li key={state}>
                <Link href={`${here}?state=${state}`}>
                  {LINK_STATE[state]}: {count}
                </Link>
              </li>
            ))}
          </ul>
          {contributor && <Form action={checkTrace} testId="check" submitLabel="Check now" hidden={{ project_id: projectId }} disabled={t.checking} />}
        </section>

        <section className="card" aria-labelledby="gaps" data-testid="gaps">
          <h2 id="gaps">Coverage</h2>
          <p>
            {t.coverage.requirements} requirements
            {t.coverage.withheld ? `, ${t.coverage.withheld} withheld from you` : ""}.
          </p>
          {gaps.map(([state, refs]) => (
            <p key={state} data-testid={`gap-${state}`}>
              {GAP_LABEL[state]}: {refs.length ? <Link href={`${here}?state=${state}`}>{refs.length} (requirement {refs.map((r) => r.requirement_n).join(", ")})</Link> : "none"}
            </p>
          ))}
        </section>

        {attention.length > 0 && (
          <section className="card" aria-labelledby="changes" data-testid="changes">
            <h2 id="changes">Changed in Jira: decide</h2>
            <p className="hint">
              Taking Jira's value updates the breakdown. Keeping ours proposes it in the <Link href={`/projects/${p.id}/breakdown/review`}>next review</Link>, and it is sent once that is
              approved and published.
            </p>
            {contributor && inReview && (
              <p className="alert warning" role="status" data-testid="trace-locked">
                The breakdown is in review: decide here once the review is settled.
              </p>
            )}
            {!contributor && (
              <p className="hint" data-testid="decide-why">
                Contributors decide. You can follow the changes here.
              </p>
            )}
            {attention.map((x) => (
              <Change key={`${x.id}-${x.version}`} node={x} projectId={projectId} editable={contributor && !inReview} />
            ))}
          </section>
        )}

        <section className="card" aria-labelledby="find">
          <h2 id="find">Find</h2>
          <form method="get" action={here} className="stack" data-testid="find">
            <label>
              Jira key
              <input name="jira_key" defaultValue={asked.jira_key} maxLength={64} />
            </label>
            <label>
              Requirement number
              <input name="requirement" defaultValue={asked.requirement} inputMode="numeric" pattern="[0-9]*" />
            </label>
            <label>
              State
              <select name="state" defaultValue={filters.state ?? ""}>
                <option value="">Any</option>
                {Object.entries(FILTERS).map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
            <button type="submit" className="primary">
              Find
            </button>
          </form>
          {Object.keys(filters).length > 0 && <Link href={here}>Show everything</Link>}
        </section>

        <section aria-labelledby="requirements">
          <h2 id="requirements">Requirements</h2>
          {t.requirements.length ? (
            <ul className="plain" data-testid="trace-requirements">
              {t.requirements.map((r) => (
                <Requirement key={`${r.baseline_id}-${r.requirement_n}`} r={r} nodes={nodes} projectId={projectId} />
              ))}
            </ul>
          ) : (
            <p className="hint" data-testid="no-requirements">
              {Object.keys(filters).length ? "No requirement matches." : "The breakdown uses no approved requirements baseline."}
            </p>
          )}
          {t.next_cursor && (
            <Link href={query({ cursor: t.next_cursor })} data-testid="next-page">
              Next page
            </Link>
          )}
        </section>

        {t.without_requirement.length > 0 && (
          <section className="card" aria-labelledby="manual" data-testid="without-requirement">
            <h2 id="manual">Written without a requirement</h2>
            <ul>
              {t.without_requirement.map((x) => (
                <NodeRow key={x.id} node={x} projectId={projectId} />
              ))}
            </ul>
          </section>
        )}
      </div>
    </main>
  );
}
