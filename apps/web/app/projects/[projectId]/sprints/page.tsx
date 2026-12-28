import Link from "next/link";
import { notFound } from "next/navigation";

import { refreshSprints } from "@/app/sprint-actions";
import { FreshnessBanner } from "@/components/FreshnessBanner";
import { ProblemAlert } from "@/components/knowledge/ProblemAlert";
import { Form } from "@/components/requirements/Forms";
import { apiClient } from "@/lib/api";
import { read } from "@/lib/read";
import {
  CATEGORIES,
  CATEGORY_LABEL,
  dates,
  hiddenLines,
  pts,
  STATE_LABEL,
  tally,
  when,
  type Category,
  type Load,
  type SourceFreshness,
  type SprintBoard,
} from "@/lib/sprints";

export const dynamic = "force-dynamic";

/** INPROOM-353 / story INPROOM-51: the sprint board. A sprint's progress by status category and its allocation
 * per person (and per team when Team is mapped), from what the Jira sync keeps, with how fresh it is. Issues the
 * reader may not see are only counted. Nothing here calls Jira; Refresh queues a sync. */

type Search = Record<string, string | string[] | undefined>;
const one = (v: string | string[] | undefined) => (Array.isArray(v) ? v[0] : v) || undefined;

function Freshness({ projectId, source, canRefresh }: { projectId: string; source: SourceFreshness; canRefresh: boolean }) {
  const error = source.sprint_read.error as { code?: string; title?: string; explanation?: string; action?: string; message?: string } | null;
  return (
    <section aria-labelledby="freshness" className="card" data-testid="sprint-freshness">
      <h2 id="freshness">How fresh this is</h2>
      <FreshnessBanner health={source.health} dataAsOf={source.data_as_of} />
      <p>
        Jira project <code>{source.jira_key}</code>: issues as of <strong data-testid="data-as-of">{when(source.data_as_of)}</strong>; sprints last
        checked <strong data-testid="sprints-read-at">{when(source.sprint_read.read_at)}</strong>.
        {source.next_due_at && <> Next sync due {when(source.next_due_at)}.</>}
      </p>
      {error && (
        <div className="alert warning" role="status" data-testid="sprint-read-error">
          <strong>The last sprint read failed{error.title ? `: ${error.title}` : ""}.</strong> {error.explanation ?? error.message}{" "}
          {error.action} The board shows the sprints from the last successful read.
        </div>
      )}
      {!source.facts_ready && (
        <p className="alert warning" role="status" data-testid="facts-not-ready">
          Issue details for the board are built by a full sync, which has not run yet.
          {canRefresh ? " Refresh now runs one." : " They appear after the next full sync."}
        </p>
      )}
      {canRefresh && (
        <Form
          action={refreshSprints}
          testId="sprint-refresh"
          submitLabel="Refresh now"
          hidden={{ project_id: projectId, source_id: source.source_id, full: source.facts_ready ? "0" : "1" }}
        />
      )}
    </section>
  );
}

/** Counts per category and in total; each links to the matching issues when the row can be filtered on. */
function LoadCells({ load, href }: { load: Load; href?: (c?: Category) => string }) {
  return (
    <>
      {CATEGORIES.map((c) => {
        const t = load.by_category[c];
        return (
          <td key={c}>
            {t && t.issues ? href ? <Link href={href(c)}>{t.issues}</Link> : t.issues : 0}
            {t && t.issues ? <span className="hint"> · {pts(t.points)} pts</span> : null}
          </td>
        );
      })}
      <td>
        {href ? <Link href={href()}>{load.total.issues}</Link> : load.total.issues}
        <span className="hint"> · {pts(load.total.points)} pts</span>
        {load.total.unestimated > 0 && <span className="hint"> ({load.total.unestimated} not estimated)</span>}
      </td>
    </>
  );
}

export default async function SprintsPage({
  params,
  searchParams,
}: {
  params: Promise<{ projectId: string }>;
  searchParams: Promise<Search>;
}) {
  const { projectId } = await params;
  const q = await searchParams;
  const api = await apiClient(`/projects/${projectId}/sprints`);
  const path = { params: { path: { project_id: projectId } } };
  const [{ data: project, response }, { data: perms }, list] = await Promise.all([
    api.GET("/v1/projects/{project_id}", path),
    api.GET("/v1/projects/{project_id}/permissions/me", path),
    read(api.GET("/v1/projects/{project_id}/sprints", path)),
  ]);
  if (!project || !perms || response.status === 404 || response.status === 422) notFound();
  const canRefresh = perms.permissions.includes("project.source.manage");
  const base = `/projects/${projectId}/sprints`;

  const head = (
    <>
      <h1>Sprints</h1>
      <p className="crumbs">
        <Link href={`/projects/${projectId}`}>{project.name}</Link> / Sprints
      </p>
    </>
  );
  if (list.problem) {
    return (
      <main className="sprints">
        {head}
        <ProblemAlert problem={list.problem} what="Could not load the sprints" retry={base} />
      </main>
    );
  }
  const { boards, sources } = list.data;
  const sprintIds = new Set(boards.flatMap((b) => b.sprints.map((s) => s.id)));
  const asked = one(q.sprint);
  const chosen = asked && sprintIds.has(asked) ? asked : (boards.find((b) => b.default_sprint_id)?.default_sprint_id ?? undefined);

  if (!chosen) {
    return (
      <main className="sprints">
        {head}
        <p className="alert info" role="status" data-testid="no-sprints">
          {sources.length === 0
            ? "This project has no Jira source. Add one under Sources to see its sprints."
            : "No sprints yet: the Jira source has no scrum board with sprints, or its boards have not been read yet."}
        </p>
        {sources.map((s) => (
          <Freshness key={s.source_id} projectId={projectId} source={s} canRefresh={canRefresh} />
        ))}
      </main>
    );
  }

  const view = one(q.view) === "teams" ? "teams" : "people";
  const category = CATEGORIES.find((c) => c === one(q.category));
  const assignee = one(q.assignee);
  const unassigned = one(q.unassigned) === "1";
  const team = one(q.team);
  const cursor = one(q.cursor);
  const sprintPath = { params: { path: { project_id: projectId, sprint_id: chosen } } };
  const [summary, issues] = await Promise.all([
    read(api.GET("/v1/projects/{project_id}/sprints/{sprint_id}", sprintPath)),
    read(
      api.GET("/v1/projects/{project_id}/sprints/{sprint_id}/issues", {
        params: {
          path: { project_id: projectId, sprint_id: chosen },
          query: { category, assignee: unassigned ? undefined : assignee, unassigned: unassigned || undefined, team, cursor },
        },
      }),
    ),
  ]);

  /** A link to this sprint with these filters (the view kept); filters not given are cleared. */
  const link = (f: { category?: Category; assignee?: string | null; team?: string; view?: string; cursor?: string } = {}) => {
    const u = new URLSearchParams({ sprint: chosen });
    const v = f.view ?? view;
    if (v === "teams") u.set("view", "teams");
    if (f.category) u.set("category", f.category);
    if (f.assignee === null) u.set("unassigned", "1");
    else if (f.assignee) u.set("assignee", f.assignee);
    if (f.team) u.set("team", f.team);
    if (f.cursor) u.set("cursor", f.cursor);
    return `${base}?${u}`;
  };
  const filters = { category, assignee: unassigned ? null : assignee, team };
  const filtered = Boolean(category || assignee || unassigned || team);

  const chooser = (
    <form method="get" action={base} className="row" data-testid="sprint-chooser">
      <label htmlFor="sprint">Sprint</label>
      <select id="sprint" name="sprint" defaultValue={chosen}>
        {boards.map((b) => (
          <optgroup key={`${b.source_id}:${b.id}`} label={`${b.name} (${b.jira_key})`}>
            {b.sprints.map((s) => (
              <option key={s.id} value={s.id}>
                {s.name} — {STATE_LABEL[s.state]}
              </option>
            ))}
          </optgroup>
        ))}
      </select>
      {view === "teams" && <input type="hidden" name="view" value="teams" />}
      <button type="submit">Show</button>
    </form>
  );

  if (summary.problem) {
    return (
      <main className="sprints">
        {head}
        {chooser}
        <ProblemAlert
          problem={summary.problem}
          what={summary.problem.code === "SPRINT_NOT_FOUND" ? "This sprint is no longer in Jira" : "Could not load the sprint"}
          retry={base}
        />
      </main>
    );
  }
  const b: SprintBoard = summary.data;
  const hidden = hiddenLines(b.hidden);
  const rows = view === "teams" && b.teams ? b.teams : b.assignees;

  return (
    <main className="sprints">
      {head}
      {chooser}
      <Freshness projectId={projectId} source={b.source} canRefresh={canRefresh} />

      <section aria-labelledby="sprint-title" className="card" data-testid="sprint-summary">
        <h2 id="sprint-title">
          {b.sprint.name} <span className={`chip ${b.sprint.state}`}>{STATE_LABEL[b.sprint.state]}</span>
        </h2>
        <p>
          {b.board_name} · {dates(b.sprint)}
          {b.sprint.state === "closed" && b.sprint.complete_at && <> · completed {when(b.sprint.complete_at)}</>}
        </p>
        <p>
          <Link href={`/projects/${projectId}/readiness?scope=sprint:${b.sprint.id}`} data-testid="sprint-readiness-link">
            Story readiness for this sprint
          </Link>
        </p>
        <p className="hint" data-testid="issues-read-at">
          Which issues are in this sprint was last read from Jira {when(b.issues_read_at)}.
        </p>
        {b.sprint.goal && (
          <p data-testid="sprint-goal">
            <strong>Goal:</strong> {b.sprint.goal}
          </p>
        )}
        {b.sprint.state === "closed" && <p className="hint">A closed sprint shows each issue&apos;s current status.</p>}
        <p data-testid="sprint-totals">
          <strong>{tally(b.totals.total)}</strong>
          {b.carried_over > 0 && (
            <span data-testid="carried-over">
              {" "}
              · {b.carried_over} carried over from an earlier sprint
            </span>
          )}
        </p>
        {hidden.length > 0 && (
          <div className="alert info" role="status" data-testid="hidden-items">
            <strong>Not shown:</strong>
            <ul>
              {hidden.map((h) => (
                <li key={h}>{h}</li>
              ))}
            </ul>
          </div>
        )}
        <div className="columns" data-testid="category-columns">
          {CATEGORIES.map((c) => (
            <div key={c} data-testid={`category-${c}`}>
              <h3>
                <Link href={link({ category: c })}>{CATEGORY_LABEL[c]}</Link>
              </h3>
              <p>{tally(b.totals.by_category[c] ?? { issues: 0, points: 0, unestimated: 0 })}</p>
              <ul className="plain">
                {b.statuses
                  .filter((s) => s.category === c)
                  .map((s) => (
                    <li key={s.name}>
                      {s.name}: {s.issues}
                    </li>
                  ))}
              </ul>
            </div>
          ))}
        </div>
      </section>

      <section aria-labelledby="allocation" className="card" data-testid="allocation">
        <h2 id="allocation">Allocation</h2>
        <p role="group" aria-label="Allocation view">
          {view === "people" ? <strong aria-current="true">People</strong> : <Link href={link({ ...filters, view: "people" })}>People</Link>}
          {" · "}
          {b.teams === null || b.teams === undefined ? (
            <span className="hint" data-testid="no-team-mapping">
              Teams (the Jira source maps no Team field)
            </span>
          ) : view === "teams" ? (
            <strong aria-current="true">Teams</strong>
          ) : (
            <Link href={link({ ...filters, view: "teams" })} data-testid="teams-view">
              Teams
            </Link>
          )}
        </p>
        <table data-testid={view === "teams" && b.teams ? "team-table" : "people-table"}>
          <caption className="visually-hidden">Issues and points per {view === "teams" && b.teams ? "team" : "person"}, by status category</caption>
          <thead>
            <tr>
              <th scope="col">{view === "teams" && b.teams ? "Team" : "Assignee"}</th>
              {CATEGORIES.map((c) => (
                <th key={c} scope="col">
                  {CATEGORY_LABEL[c]}
                </th>
              ))}
              <th scope="col">Total</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => {
              const isTeam = "team" in r;
              const named = isTeam ? r.team : r.assignee_id;
              // "No team" cannot be filtered on: its counts are not links.
              const href = isTeam
                ? r.team
                  ? (c?: Category) => link({ category: c, team: r.team ?? undefined })
                  : undefined
                : (c?: Category) => link({ category: c, assignee: r.assignee_id ?? null });
              return (
                <tr key={named ?? "none"}>
                  <th scope="row">{r.name}</th>
                  <LoadCells load={r} href={href} />
                </tr>
              );
            })}
          </tbody>
        </table>
      </section>

      <section aria-labelledby="issues" className="card" data-testid="sprint-issues">
        <h2 id="issues">Issues</h2>
        {filtered && (
          <p data-testid="active-filters">
            Showing{category && <> {CATEGORY_LABEL[category]}</>} issues
            {unassigned && <> with no assignee</>}
            {assignee && !unassigned && <> assigned to {b.assignees.find((a) => a.assignee_id === assignee)?.name ?? assignee}</>}
            {team && <> of team {team}</>}. <Link href={link()}>Clear filters</Link>
          </p>
        )}
        {issues.problem ? (
          <ProblemAlert problem={issues.problem} what="Could not load the issues" retry={link(filters)} />
        ) : issues.data.items.length === 0 ? (
          <p data-testid="no-issues">No issues {filtered ? "match these filters" : "to show"}.</p>
        ) : (
          <table data-testid="issue-table">
            <caption className="visually-hidden">Issues in {b.sprint.name}</caption>
            <thead>
              <tr>
                <th scope="col">Key</th>
                <th scope="col">Type</th>
                <th scope="col">Status</th>
                <th scope="col">Assignee</th>
                <th scope="col">Points</th>
                <th scope="col">Team</th>
                <th scope="col">Carried over from</th>
              </tr>
            </thead>
            <tbody>
              {issues.data.items.map((i) => (
                <tr key={i.issue_id} data-testid="issue-row">
                  <th scope="row">
                    <code>{i.key}</code>
                    {i.parent_key && <span className="hint"> in {i.parent_key}</span>}
                  </th>
                  <td>{i.issue_type ?? "—"}</td>
                  <td>
                    {i.status ?? "—"} <span className="hint">({CATEGORY_LABEL[i.category as Category]})</span>
                  </td>
                  <td>{i.assignee_name ?? "Unassigned"}</td>
                  <td>{i.points === null || i.points === undefined ? <span className="hint">not estimated</span> : pts(i.points)}</td>
                  <td>{i.team ?? "—"}</td>
                  <td data-testid="carried-from">{i.carried_over_from.join(", ") || "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        <nav aria-label="Issue pages" className="row">
          {cursor && (
            <Link href={link(filters)} data-testid="issues-first">
              First page
            </Link>
          )}
          {!issues.problem && issues.data.next_cursor && (
            <Link href={link({ ...filters, cursor: issues.data.next_cursor })} data-testid="issues-next">
              Next page
            </Link>
          )}
        </nav>
      </section>
    </main>
  );
}
