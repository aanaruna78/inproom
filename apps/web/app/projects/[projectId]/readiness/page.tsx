import Link from "next/link";
import { notFound } from "next/navigation";

import { analyse, overrideStory, withdrawOverride } from "@/app/readiness-actions";
import { ProblemAlert } from "@/components/knowledge/ProblemAlert";
import { Field, Form, Poll } from "@/components/requirements/Forms";
import { apiClient, type Problem } from "@/lib/api";
import { encodeItem, explorerHref } from "@/lib/knowledge";
import { read } from "@/lib/read";
import {
  active,
  CHECK_LABEL,
  citationText,
  KIND_LABEL,
  OUTCOME_LABEL,
  parseScope,
  RUN_LABEL,
  runNotes,
  scopeValue,
  STATUS_HINT,
  STATUS_LABEL,
  STATUSES,
  WHERE_LABEL,
  type ReadinessRun,
  type ReadinessStory,
  type ReadinessStoryDetail,
  type Scope,
  type Status,
} from "@/lib/readiness";
import { STATE_LABEL, when } from "@/lib/sprints";

export const dynamic = "force-dynamic";

/** INPROOM-358 / story INPROOM-52: story readiness. A contributor analyses a sprint or a source's backlog; every
 * story gets needs review, needs clarification or ready, with its reasons, citations and dependencies. A product
 * owner or admin can mark one ready for its current revision, with a reason. Nothing here writes to Jira. */

type Search = Record<string, string | string[] | undefined>;
const one = (v: string | string[] | undefined) => (Array.isArray(v) ? v[0] : v) || undefined;
type Name = (userId: string) => string;
const GROUP = 10; // stories per group when all groups are shown
const PAGE = 50;

type Dependencies = {
  blockers?: { issue_id: string; key: string; status?: string | null; where: string }[];
  blocking?: { issue_id: string; key: string }[];
  related?: { type?: string | null; key: string }[];
  parent_key?: string | null;
  cycle?: { keys: string[]; hidden: number } | null;
  hidden_blockers?: { withheld: number; outside: number };
};

const deps = (s: ReadinessStory) => (s.dependencies ?? {}) as Dependencies;
const hasKind = (s: ReadinessStory, ...kinds: string[]) => s.findings.some((f) => kinds.includes(f.kind));

function Flags({ s }: { s: ReadinessStory }) {
  const d = deps(s);
  return (
    <span className="flags">
      {s.effective_status !== s.status && <span className="chip st-ready">Ready by override</span>}
      {s.override?.lapsed && <span className="chip lapsed">Override lapsed</span>}
      {d.cycle && <span className="chip st-review">In a cycle</span>}
      {hasKind(s, "open_blocker", "hidden_blocker") && <span className="chip st-review">Blocked</span>}
      {s.stale.any && <span className="chip stale">Changed since</span>}
    </span>
  );
}

function RunStatus({ run, canRun, projectId, scope, name }: { run: ReadinessRun; canRun: boolean; projectId: string; scope: Scope; name: Name }) {
  const model = run.model as { rules_only?: { code: string; reason: string }; degraded?: { code: string; reason: string } };
  const notes = runNotes(run);
  return (
    <section aria-labelledby="run-title" className="card" data-testid="readiness-run">
      <Poll active={active(run)} />
      <h2 id="run-title">
        {run.sprint ? run.sprint.name : "Backlog"} <span className={`chip run-${run.status}`} data-testid="run-status">{RUN_LABEL[run.status]}</span>
      </h2>
      <p className="hint">
        Asked by {name(run.requested_by)} {when(run.created_at)}
        {run.finished_at && <> · finished {when(run.finished_at)}</>}
      </p>
      {active(run) && (
        <p role="status" data-testid="run-progress">
          Analysing {run.counts.in_scope ?? "the"} stories. This page updates by itself.
        </p>
      )}
      {run.status === "failed" && run.error && (
        <div className="alert error" role="alert" data-testid="run-failed">
          <strong>The analysis failed.</strong> {run.error.message}
        </div>
      )}
      {model.rules_only && (
        <p className="alert info" role="status" data-testid="rules-only">
          <strong>Rules only:</strong> {model.rules_only.reason}. Criteria, description, estimate and dependencies were checked; the story
          was not checked against its linked issues and the project&apos;s documents.
        </p>
      )}
      {model.degraded && (
        <p className="alert warning" role="status" data-testid="run-partial">
          <strong>Partly checked:</strong> the model stopped answering ({model.degraded.code}) during the analysis.{" "}
          {run.counts.context_not_checked ?? 0} of the stories were checked by the rules only. {canRun && "Analyse again later to check them fully."}
        </p>
      )}
      {notes.length > 0 && (
        <ul className="hint" data-testid="run-notes">
          {notes.map((n) => (
            <li key={n}>{n}</li>
          ))}
        </ul>
      )}
      {!active(run) && (
        <p data-testid="run-counts">
          {STATUSES.map((s) => (
            <span key={s} className="count">
              <strong>{run.counts[s] ?? 0}</strong> {STATUS_LABEL[s].toLowerCase()}
            </span>
          ))}
        </p>
      )}
      {canRun && !active(run) && (
        <Form action={analyse} testId="analyse-again" submitLabel="Analyse again" hidden={{ project_id: projectId, scope: scopeValue(scope) }} />
      )}
    </section>
  );
}

function Detail({
  s,
  projectId,
  canOverride,
  canRun,
  scope,
  back,
  name,
}: {
  s: ReadinessStoryDetail;
  projectId: string;
  canOverride: boolean;
  canRun: boolean;
  scope: Scope;
  back: string;
  name: Name;
}) {
  const d = deps(s);
  const jira = (key: string) => `${s.jira_base_url}/browse/${encodeURIComponent(key)}`;
  const cite = (c: Record<string, unknown>) => {
    if (c.type === "issue" || c.type === "story") return jira(String(c.key));
    if (c.type === "document" && c.kind && c.source_id && c.external_id)
      return explorerHref(projectId, {}, { item: encodeItem({ kind: String(c.kind), source_id: String(c.source_id), external_id: String(c.external_id) }) });
    return null;
  };
  const hidden = s.hidden.findings + s.hidden.dependencies;
  return (
    <section aria-labelledby="story-title" className="card detail" data-testid="story-detail" id="story">
      <h2 id="story-title">
        <a href={jira(s.key)} data-testid="story-jira-link">
          {s.key}
        </a>{" "}
        {s.summary}
      </h2>
      <p>
        <span className={`chip st-${s.effective_status}`} data-testid="story-status">
          {STATUS_LABEL[s.effective_status as Status]}
        </span>
        {s.effective_status !== s.status && <span className="hint"> (computed: {STATUS_LABEL[s.status as Status]})</span>}
        <span className="hint"> · from the analysis of {when(s.run.finished_at)}</span> · <Link href={back}>Close</Link>
      </p>
      {s.stale.any && (
        <div className="alert warning" role="status" data-testid="story-stale">
          <strong>Changed since this analysis:</strong>{" "}
          {[s.stale.story && "the story changed in Jira", s.stale.documents > 0 && `${s.stale.documents} cited document(s) changed`].filter(Boolean).join(" and ")}.{" "}
          {canRun ? "Analyse again to see its current readiness." : "Ask a contributor to analyse again."}
          {canRun && <Form action={analyse} testId="stale-analyse" submitLabel="Analyse again" hidden={{ project_id: projectId, scope: scopeValue(scope) }} />}
        </div>
      )}
      {s.override?.lapsed && (
        <p className="alert warning" role="status" data-testid="override-lapsed">
          <strong>The override lapsed:</strong> {name(s.override.set_by)} marked it ready on {when(s.override.set_at)} (&ldquo;{s.override.reason}&rdquo;), but
          the story has changed in Jira since. The computed status applies.
        </p>
      )}
      {s.override && !s.override.lapsed && (
        <p className="alert success" role="status" data-testid="override-active">
          <strong>Marked ready</strong> by {name(s.override.set_by)} on {when(s.override.set_at)}: &ldquo;{s.override.reason}&rdquo;
        </p>
      )}
      {hidden > 0 && (
        <p className="alert info" role="status" data-testid="story-hidden">
          {s.hidden.findings > 0 && <>{s.hidden.findings} finding(s) </>}
          {s.hidden.findings > 0 && s.hidden.dependencies > 0 && "and "}
          {s.hidden.dependencies > 0 && <>{s.hidden.dependencies} dependency(ies) </>}
          refer to issues or documents you can no longer see. They still count in the status: check them in Jira.
        </p>
      )}

      <h3>Checks</h3>
      <table data-testid="story-checks">
        <caption className="visually-hidden">Checks of {s.key}</caption>
        <thead>
          <tr>
            <th scope="col">Check</th>
            <th scope="col">Outcome</th>
            <th scope="col">Why</th>
          </tr>
        </thead>
        <tbody>
          {s.checks.map((c) => (
            <tr key={String(c.check)}>
              <th scope="row">{CHECK_LABEL[String(c.check)] ?? String(c.check)}</th>
              <td>{OUTCOME_LABEL[String(c.outcome)] ?? String(c.outcome)}</td>
              <td>{c.reason ? String(c.reason) : "—"}</td>
            </tr>
          ))}
        </tbody>
      </table>

      <h3>Findings</h3>
      {s.findings.length === 0 ? (
        <p data-testid="no-findings">None.</p>
      ) : (
        <ol className="findings" data-testid="story-findings">
          {s.findings.map((f) => (
            <li key={f.n} data-testid={`finding-${f.kind}`}>
              <strong>{KIND_LABEL[f.kind] ?? f.kind}</strong> <span className={`chip st-${f.leads_to}`}>{STATUS_LABEL[f.leads_to]}</span>
              <p>{f.detail}</p>
              {f.citations.length > 0 && (
                <p className="hint">
                  Cites:{" "}
                  {f.citations.map((c, i) => {
                    const href = cite(c);
                    return (
                      <span key={i} data-testid="citation">
                        {i > 0 && "; "}
                        {href ? <a href={href}>{citationText(c)}</a> : citationText(c)}
                      </span>
                    );
                  })}
                </p>
              )}
            </li>
          ))}
        </ol>
      )}

      <h3>Dependencies</h3>
      <ul className="plain" data-testid="story-dependencies">
        {(d.blockers ?? []).map((b) => (
          <li key={b.issue_id}>
            Blocked by <a href={jira(b.key)}>{b.key}</a> ({b.status ?? "status unknown"}, {WHERE_LABEL[b.where] ?? b.where})
          </li>
        ))}
        {(d.blocking ?? []).map((b) => (
          <li key={b.issue_id}>
            Blocks <a href={jira(b.key)}>{b.key}</a>
          </li>
        ))}
        {(d.related ?? []).map((r) => (
          <li key={`${r.type}:${r.key}`}>
            {r.type ?? "Linked"}: <a href={jira(r.key)}>{r.key}</a>
          </li>
        ))}
        {d.parent_key && (
          <li>
            Parent: <a href={jira(d.parent_key)}>{d.parent_key}</a>
          </li>
        )}
        {d.cycle && (
          <li data-testid="story-cycle">
            <strong>Cycle:</strong> {[...new Set(d.cycle.keys)].join(" → ")}
            {d.cycle.hidden > 0 && <> and {d.cycle.hidden} issue(s) you cannot see</>}
          </li>
        )}
        {!d.blockers?.length && !d.blocking?.length && !d.related?.length && !d.parent_key && !d.cycle && <li>No Jira links.</li>}
      </ul>

      {canOverride && (
        <div className="override" data-testid="override">
          <h3>Override</h3>
          {s.override && !s.override.lapsed ? (
            <Form action={withdrawOverride} testId="withdraw-override" submitLabel="Withdraw override" danger hidden={{ project_id: projectId, issue_id: s.issue_id }} />
          ) : s.current_revision_sha256 ? (
            <Form
              action={overrideStory}
              testId="override-form"
              submitLabel="Mark ready"
              hidden={{ project_id: projectId, issue_id: s.issue_id, revision_sha256: s.current_revision_sha256 }}
            >
              <p className="hint">
                For the story as it is now in Jira. It lapses as soon as the story changes. The reason is recorded in the audit log.
              </p>
              <Field name="reason" label="Why is it ready anyway?" rows={3} required maxLength={1000} />
            </Form>
          ) : (
            <p className="hint">The story&apos;s Jira record is not stored yet: sync the source, then decide.</p>
          )}
        </div>
      )}
    </section>
  );
}

export default async function ReadinessPage({
  params,
  searchParams,
}: {
  params: Promise<{ projectId: string }>;
  searchParams: Promise<Search>;
}) {
  const { projectId } = await params;
  const q = await searchParams;
  const base = `/projects/${projectId}/readiness`;
  const api = await apiClient(base);
  const path = { params: { path: { project_id: projectId } } };
  const [{ data: project, response }, { data: perms }, list, { data: members }] = await Promise.all([
    api.GET("/v1/projects/{project_id}", path),
    api.GET("/v1/projects/{project_id}/permissions/me", path),
    read(api.GET("/v1/projects/{project_id}/sprints", path)),
    api.GET("/v1/projects/{project_id}/members", path),
  ]);
  const names = new Map((members ?? []).map((m) => [m.user_id, m.display_name || m.email || "a project member"]));
  const name: Name = (id) => names.get(id) ?? "a former member";
  if (!project || !perms || response.status === 404 || response.status === 422) notFound();
  const canRun = perms.permissions.includes("project.requirements.edit");
  const canOverride = perms.permissions.includes("project.requirements.approve");

  const head = (
    <>
      <h1>Readiness</h1>
      <p className="crumbs">
        <Link href={`/projects/${projectId}`}>{project.name}</Link> / Readiness · <Link href={`/projects/${projectId}/sprints`}>Sprints</Link>
      </p>
    </>
  );
  if (list.problem) {
    return (
      <main className="readiness">
        {head}
        <ProblemAlert problem={list.problem} what="Could not load the sprints" retry={base} />
      </main>
    );
  }
  const { boards, sources } = list.data;
  const sprintIds = new Set(boards.flatMap((b) => b.sprints.map((s) => s.id)));
  const sourceIds = new Set(sources.map((s) => s.source_id));
  const asked = parseScope(one(q.scope));
  const fallback = boards.find((b) => b.default_sprint_id)?.default_sprint_id;
  const scope: Scope | null =
    asked && (asked.kind === "sprint" ? sprintIds.has(asked.id) : sourceIds.has(asked.id))
      ? asked
      : fallback
        ? { kind: "sprint", id: fallback }
        : sources[0]
          ? { kind: "backlog", id: sources[0].source_id }
          : null;

  if (!scope) {
    return (
      <main className="readiness">
        {head}
        <p className="alert info" role="status" data-testid="no-scope">
          This project has no Jira source. Add one under Sources to analyse its stories.
        </p>
      </main>
    );
  }

  const chooser = (
    <form method="get" action={base} className="row" data-testid="scope-chooser">
      <label htmlFor="scope">Analyse</label>
      <select id="scope" name="scope" defaultValue={scopeValue(scope)}>
        {boards.map((b) => (
          <optgroup key={`${b.source_id}:${b.id}`} label={`${b.name} (${b.jira_key})`}>
            {b.sprints
              .filter((s) => s.state !== "closed")
              .map((s) => (
                <option key={s.id} value={`sprint:${s.id}`}>
                  {s.name} — {STATE_LABEL[s.state]}
                </option>
              ))}
          </optgroup>
        ))}
        <optgroup label="Backlog">
          {sources.map((s) => (
            <option key={s.source_id} value={`backlog:${s.source_id}`}>
              Backlog of {s.jira_key}
            </option>
          ))}
        </optgroup>
      </select>
      <button type="submit">Show</button>
    </form>
  );

  const runId = one(q.run);
  const runs = runId
    ? null
    : await read(
        api.GET("/v1/projects/{project_id}/readiness/runs", {
          params: {
            path: { project_id: projectId },
            query: scope.kind === "sprint" ? { scope: "sprint", sprint_id: scope.id, limit: 1 } : { scope: "backlog", source_id: scope.id, limit: 1 },
          },
        }),
      );
  const runRead: { data: ReadinessRun | null; problem?: undefined } | { data?: undefined; problem: Problem } = runId
    ? await read(api.GET("/v1/projects/{project_id}/readiness/runs/{run_id}", { params: { path: { project_id: projectId, run_id: runId } } }))
    : runs?.problem
      ? { problem: runs.problem }
      : { data: runs?.data?.items[0] ?? null };
  if (runRead.problem) {
    return (
      <main className="readiness">
        {head}
        {chooser}
        <ProblemAlert problem={runRead.problem} what="Could not load the analysis" retry={`${base}?scope=${scopeValue(scope)}`} />
      </main>
    );
  }
  const run = runRead.data;
  const here = (f: { status?: Status; cursor?: string; story?: string } = {}) => {
    const u = new URLSearchParams({ scope: scopeValue(scope) });
    if (run) u.set("run", run.id);
    if (f.status) u.set("status", f.status);
    if (f.cursor) u.set("cursor", f.cursor);
    if (f.story) u.set("story", f.story);
    return `${base}?${u}${f.story ? "#story" : ""}`;
  };

  const focus = STATUSES.find((s) => s === one(q.status));
  const cursor = one(q.cursor);
  const storyId = one(q.story);
  const shown = focus ? [focus] : [...STATUSES];
  const [groups, detail] = await Promise.all([
    run && !active(run) && run.status !== "failed"
      ? Promise.all(
          shown.map((status) =>
            read(
              api.GET("/v1/projects/{project_id}/readiness/runs/{run_id}/stories", {
                params: {
                  path: { project_id: projectId, run_id: run.id },
                  query: { status, limit: focus ? PAGE : GROUP, cursor: focus ? cursor : undefined },
                },
              }),
            ),
          ),
        )
      : Promise.resolve(null),
    storyId
      ? read(api.GET("/v1/projects/{project_id}/readiness/stories/{issue_id}", { params: { path: { project_id: projectId, issue_id: storyId } } }))
      : Promise.resolve(null),
  ]);
  const withheldSince = groups?.find((g) => g.data)?.data?.hidden ?? 0;

  return (
    <main className="readiness">
      {head}
      {chooser}
      {!run ? (
        <section className="card" data-testid="no-run">
          <p>
            {scope.kind === "sprint" ? "This sprint" : "This backlog"} has not been analysed yet.{" "}
            {canRun ? "Analyse checks each story's criteria, description, estimate, Jira links and, when a model is configured, the project's documents." : "Ask a contributor to analyse it."}
          </p>
          {canRun && <Form action={analyse} testId="analyse" submitLabel="Analyse" hidden={{ project_id: projectId, scope: scopeValue(scope) }} />}
        </section>
      ) : (
        <RunStatus run={run} canRun={canRun} projectId={projectId} scope={scope} name={name} />
      )}

      {detail?.problem && <ProblemAlert problem={detail.problem} what="Could not load that story" retry={here()} />}
      {detail?.data && <Detail s={detail.data} projectId={projectId} canOverride={canOverride} canRun={canRun} scope={scope} back={here({ status: focus })} name={name} />}

      {groups && (
        <>
          {withheldSince > 0 && (
            <p className="alert info" role="status" data-testid="stories-hidden">
              {withheldSince} {withheldSince === 1 ? "story" : "stories"} of this analysis {withheldSince === 1 ? "is" : "are"} now hidden by the source&apos;s security
              settings, or gone from Jira.
            </p>
          )}
          {focus && <p><Link href={here()}>Show all groups</Link></p>}
          {shown.map((status, i) => {
            const g = groups[i];
            const total = run?.counts[status] ?? 0;
            return (
              <section key={status} aria-labelledby={`group-${status}`} className="card group" data-testid={`group-${status}`}>
                <h2 id={`group-${status}`}>
                  {STATUS_LABEL[status]} <span className="count" data-testid={`group-${status}-count`}>{total}</span>
                </h2>
                <p className="hint">{STATUS_HINT[status]}</p>
                {g.problem ? (
                  <ProblemAlert problem={g.problem} what="Could not load these stories" retry={here({ status })} />
                ) : g.data.items.length === 0 ? (
                  <p>None.</p>
                ) : (
                  <table>
                    <caption className="visually-hidden">{STATUS_LABEL[status]} stories</caption>
                    <thead>
                      <tr>
                        <th scope="col">Story</th>
                        <th scope="col">Summary</th>
                        <th scope="col">Findings</th>
                        <th scope="col">Flags</th>
                      </tr>
                    </thead>
                    <tbody>
                      {g.data.items.map((s) => (
                        <tr key={s.issue_id} data-testid="story-row" aria-current={s.issue_id === storyId || undefined}>
                          <th scope="row">
                            <Link href={here({ status: focus, cursor, story: s.issue_id })}>{s.key}</Link>
                          </th>
                          <td>{s.summary}</td>
                          <td>{s.findings.length + s.hidden.findings}</td>
                          <td>
                            <Flags s={s} />
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
                <nav aria-label={`${STATUS_LABEL[status]} pages`} className="row">
                  {!focus && total > GROUP && (
                    <Link href={here({ status })} data-testid={`group-${status}-all`}>
                      Show all {total}
                    </Link>
                  )}
                  {focus && cursor && <Link href={here({ status })}>First page</Link>}
                  {focus && g.data?.next_cursor && (
                    <Link href={here({ status, cursor: g.data.next_cursor })} data-testid="stories-next">
                      Next page
                    </Link>
                  )}
                </nav>
              </section>
            );
          })}
        </>
      )}
    </main>
  );
}
