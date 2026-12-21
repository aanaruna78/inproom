import Link from "next/link";
import { notFound } from "next/navigation";

import { addNode, decideMatch, decideSuggestion, editNode, removeNode, startRun } from "@/app/breakdown-actions";
import { ProblemAlert } from "@/components/knowledge/ProblemAlert";
import { Choice, Conflict, Field, Form, Poll } from "@/components/requirements/Forms";
import { apiClient } from "@/lib/api";
import {
  ACTION_LABEL,
  ACTIVE_RUN,
  belowOf,
  fieldLabel,
  BLOCKER_LABEL,
  CHILD_OF,
  childrenOf,
  DECISION_LABEL,
  items,
  KIND_LABEL,
  LINK_ATTENTION,
  LINK_STATE,
  LIST_FIELDS,
  MATCH_LABEL,
  nextStep,
  OPEN_FULLY_UP_TO,
  ORIGIN_LABEL,
  REVIEW_STATUS,
  RUN_LABEL,
  TEST_KINDS,
  TEXT_FIELDS,
  toggled,
  type BreakdownNode,
  type Row,
  type Item,
  type Suggestion,
  type Tree,
  type WritePlan,
} from "@/lib/breakdown";
import { read } from "@/lib/read";

import { BulkBar, MoveItem, RemovedList, SearchResults } from "./manage";

export const dynamic = "force-dynamic";

type Baselines = { id: string; draftId: string; title: string; count: number }[];
type Match = {
  classification?: string;
  jira_key?: string | null;
  issue?: { key: string; summary: string; status: string; type: string } | null;
  candidates?: string[];
  reasons?: string[];
  differences?: string[];
  decision?: string | null;
  reason?: string;
  blockers?: string[];
};

/** A list entry: uncited ones are assumptions, never presented as requirements. */
function Entry({ item }: { item: Item }) {
  return (
    <li>
      {item.text}{" "}
      {item.assumption || !item.cites?.length ? (
        <span className="chip warning" data-testid="assumption">assumption</span>
      ) : (
        <span className="hint">(requirement {item.cites.filter((n) => n !== 0).join(", ") || "your text"})</span>
      )}
    </li>
  );
}

function Fields({ fields, testId }: { fields: Record<string, unknown>; testId: string }) {
  const tests = (fields.tests ?? {}) as Record<string, unknown>;
  return (
    <div data-testid={testId}>
      {TEXT_FIELDS.filter(([k]) => fields[k]).map(([k, label]) => (
        <p key={k}>
          <strong>{label}:</strong> {String(fields[k])}
        </p>
      ))}
      {LIST_FIELDS.filter(([k]) => items(fields[k]).length).map(([k, label]) => (
        <section key={k} data-testid={`field-${k}`}>
          <h4>{label}</h4>
          <ul>
            {items(fields[k]).map((i, n) => (
              <Entry key={n} item={i} />
            ))}
          </ul>
        </section>
      ))}
      {TEST_KINDS.some(([k]) => items(tests[k]).length) && (
        <section data-testid="field-tests">
          <h4>Tests</h4>
          {TEST_KINDS.filter(([k]) => items(tests[k]).length).map(([k, label]) => (
            <div key={k}>
              <h5>{label}</h5>
              <ul>
                {items(tests[k]).map((i, n) => (
                  <Entry key={n} item={i} />
                ))}
              </ul>
            </div>
          ))}
        </section>
      )}
      {fields.confidence ? <p className="hint">Confidence: {String(fields.confidence)}</p> : null}
    </div>
  );
}

const asText = (v: unknown) => (typeof v === "string" ? v : "");
const asLines = (v: unknown) => items(v).map((i) => i.text).join("\n");

/** Proposed children, nested as the run proposed them, each accepted or rejected on its own. */
function Proposed({
  rows,
  byParent,
  ids,
  editable,
  busyRun,
}: {
  rows: Suggestion[];
  byParent: Map<string | null, Suggestion[]>;
  ids: Record<string, string>;
  editable: boolean;
  /** The run still working: what it proposed cannot be accepted yet (INPROOM-319). */
  busyRun: string | null;
}) {
  if (!rows.length) return null;
  return (
    <ul className="tree proposed">
      {rows.map((s) => {
        const p = s.payload as { kind: string; title: string; fields: Record<string, unknown> };
        const m = (s.match ?? null) as Match | null;
        const kids = byParent.get(s.id) ?? [];
        return (
          <li key={s.id} data-testid="proposed" data-kind={p.kind}>
            <details>
              <summary>
                <span className="chip">{KIND_LABEL[p.kind]}</span> <span className="chip info">Proposed</span>{" "}
                <span data-testid="proposed-title">{p.title}</span>
                {m?.classification && (
                  <span className="chip warning" data-testid="proposed-match">
                    {" "}
                    {MATCH_LABEL[m.classification] ?? m.classification}
                    {m.jira_key ? `: ${m.jira_key}` : ""}
                  </span>
                )}
                {s.withheld && <span className="hint"> ({s.withheld_reason})</span>}
              </summary>
              {!s.withheld && <Fields fields={p.fields ?? {}} testId="proposed-fields" />}
            </details>
            {editable && !s.withheld && (
              <div className="row">
                {s.run_id === busyRun ? (
                  <span className="hint" data-testid={`not-ready-${s.id}`}>
                    Still being specified: accept it when the run has finished.
                  </span>
                ) : (
                  <>
                <Form
                  action={decideSuggestion}
                  testId={`accept-${s.id}`}
                  submitLabel={kids.length ? `Accept with ${kids.length} below` : "Accept"}
                  hidden={{ ...ids, suggestion_id: s.id, version: s.version, action: "accept", kind: "child" }}
                  className="inline"
                />
                {kids.length > 0 && (
                  <Form
                    action={decideSuggestion}
                    testId={`accept-only-${s.id}`}
                    submitLabel="Accept only this"
                    hidden={{ ...ids, suggestion_id: s.id, version: s.version, action: "accept", kind: "child", include_children: "off" }}
                    className="inline"
                  />
                )}
                  </>
                )}
                <Form
                  action={decideSuggestion}
                  testId={`reject-${s.id}`}
                  submitLabel="Reject"
                  hidden={{ ...ids, suggestion_id: s.id, version: s.version, action: "reject", kind: "child" }}
                  className="inline"
                  danger
                />
              </div>
            )}
            <Proposed rows={kids} byParent={byParent} ids={ids} editable={editable} busyRun={busyRun} />
          </li>
        );
      })}
    </ul>
  );
}

type TreeItem = BreakdownNode & { child_count?: number };
type ChildPages = Map<string, { from: string | null; next: string | null }>;
const CHILD_KINDS: Record<string, string> = { epic: "Stories", story: "Subtasks", subtask: "items" };

/** The tree. `open` null: everything is shown (a small tree); otherwise only the items opened (INPROOM-348). */
function Nodes({
  rows,
  byParent,
  proposedUnder,
  byProposed,
  selected,
  here,
  ids,
  editable,
  busyRun,
  open,
  query,
  pages,
}: {
  rows: TreeItem[];
  byParent: Map<string | null, TreeItem[]>;
  proposedUnder: Map<string | null, Suggestion[]>;
  byProposed: Map<string | null, Suggestion[]>;
  selected?: string;
  here: string;
  ids: Record<string, string>;
  editable: boolean;
  busyRun: string | null;
  open: string[] | null;
  /** The page's other parameters, kept when an item is opened or closed. */
  query: string;
  /** Opened items shown from a later page of their children (INPROOM-350): where that page starts, and where the next one does. */
  pages?: ChildPages;
}) {
  const pagesParam = (m: Map<string, string>) => (m.size ? `pages=${encodeURIComponent([...m].map(([id, c]) => `${id}~${c}`).join(","))}&` : "");
  const at = new Map([...(pages ?? new Map<string, { from: string | null }>())].filter(([, v]) => v.from).map(([id, v]) => [id, v.from!]));
  return (
    <ul className="tree">
      {rows.map((n) => {
        const m = (n.match ?? null) as Match | null;
        const count = n.child_count ?? (byParent.get(n.id) ?? []).length;
        const shown = open === null || open.includes(n.id);
        const proposed = proposedUnder.get(n.id) ?? [];
        return (
          <li key={n.id} data-testid="node" data-kind={n.kind}>
            {editable && (
              <input type="checkbox" name="pick" form="bulk" value={`${n.id}:${n.version}:${n.kind}`} aria-label={`Select ${KIND_LABEL[n.kind]} ${n.title}`} data-testid="pick" />
            )}{" "}
            {open !== null && (count > 0 || proposed.length > 0) && (
              <Link
                href={`${here}?${query}${pagesParam(at)}open=${toggled(open, n.id)}`}
                aria-expanded={shown}
                aria-label={`${shown ? "Close" : "Open"} ${n.title} (${count} below)`}
                className="chip"
                data-testid="toggle"
              >
                {shown ? "−" : "+"} {count}
              </Link>
            )}{" "}
            <Link href={`${here}?node=${n.id}`} aria-current={selected === n.id ? "true" : undefined} data-testid="node-link">
              <span className="chip">{KIND_LABEL[n.kind]}</span> {n.title}
            </Link>{" "}
            <span className="chip" data-testid="origin">{ORIGIN_LABEL[n.origin]}</span>
            {n.jira_key && <span className="chip info"> {n.jira_key}</span>}
            {n.published_key && n.published_key !== n.jira_key && (
              <span className="chip info" data-testid="published-key">
                In Jira: {n.published_key}
              </span>
            )}
            {n.link_state && LINK_ATTENTION.includes(n.link_state) && (
              <Link className="chip warning" href={`${here}/trace?state=${n.link_state}`} data-testid="link-marker" data-state={n.link_state}>
                {LINK_STATE[n.link_state]}
              </Link>
            )}
            {n.validation.length > 0 && (
              <span className="chip warning" data-testid="validation-marker">
                {n.validation.length} to fix before publishing
              </span>
            )}
            {m?.classification && !m.decision && (
              <span className="chip warning" data-testid="match-marker">
                {MATCH_LABEL[m.classification] ?? m.classification}
              </span>
            )}
            {n.withheld && <span className="hint" data-testid="withheld"> {n.withheld_reason}</span>}
            {shown && (
              <>
                <Nodes
                  rows={byParent.get(n.id) ?? []}
                  byParent={byParent}
                  proposedUnder={proposedUnder}
                  byProposed={byProposed}
                  selected={selected}
                  here={here}
                  ids={ids}
                  editable={editable}
                  busyRun={busyRun}
                  open={open}
                  query={query}
                  pages={pages}
                />
                {open !== null && open.length > 0 && (pages?.get(n.id)?.next || pages?.get(n.id)?.from) && (
                  <p className="row" data-testid="child-pages">
                    {pages.get(n.id)!.from && (
                      <Link href={`${here}?${query}${pagesParam(new Map([...at].filter(([id]) => id !== n.id)))}open=${open.join(",")}`}>
                        First {CHILD_KINDS[n.kind]} under {n.title}
                      </Link>
                    )}{" "}
                    {pages.get(n.id)!.next && (
                      <Link href={`${here}?${query}${pagesParam(new Map([...at, [n.id, pages.get(n.id)!.next!]]))}open=${open.join(",")}`}>
                        Next {CHILD_KINDS[n.kind]} under {n.title}
                      </Link>
                    )}
                  </p>
                )}
                <Proposed rows={proposed} byParent={byProposed} ids={ids} editable={editable} busyRun={busyRun} />
              </>
            )}
          </li>
        );
      })}
    </ul>
  );
}

/** What goes with the item, and the confirmation (INPROOM-344). Jira is asked about each published issue. */
function RemoveItem({ node, below, ids, disabled }: { node: TreeItem; below: TreeItem[]; ids: Record<string, string>; disabled: boolean }) {
  const published = [node, ...below].filter((n) => n.published_key);
  return (
    <section aria-labelledby="remove" data-testid="remove">
      <h3 id="remove">Remove it</h3>
      {below.length > 0 && (
        <>
          <p>{below.length === 1 ? "This item below it goes too:" : `These ${below.length} items below it go too:`}</p>
          <ul data-testid="remove-below">
            {below.map((n) => (
              <li key={n.id}>
                <span className="chip">{KIND_LABEL[n.kind]}</span> {n.title}
                {n.published_key && ` (${n.published_key})`}
              </li>
            ))}
          </ul>
        </>
      )}
      {published.length > 0 && (
        <p className="hint" data-testid="remove-published">
          Published as {published.map((n) => n.published_key).join(", ")}. Jira is asked first: if any of these issues is still there, nothing is removed. Delete them in Jira first.
        </p>
      )}
      <p className="hint">You can restore it later from &ldquo;Removed items&rdquo;. The history is kept.</p>
      <Form
        action={removeNode}
        testId="remove-node"
        submitLabel={below.length ? `Remove ${below.length + 1} items` : `Remove this ${KIND_LABEL[node.kind]}`}
        hidden={{ ...ids, node_id: node.id, version: node.version, below: below.map((n) => n.id).join(" ") }}
        disabled={disabled}
        danger
      >
        <Field name="reason" label="Reason (optional)" maxLength={2000} />
      </Form>
    </section>
  );
}

function Plan({ plan }: { plan: WritePlan }) {
  return (
    <section className="card" aria-labelledby="plan" data-testid="plan">
      <h2 id="plan">Write plan (preview)</h2>
      <p className="hint" data-testid="plan-no-writes">
        A preview only: nothing is written to Jira here ({plan.jira_writes} Jira writes).
      </p>
      <p data-testid="plan-counts">
        {plan.counts.create ?? 0} to create · {plan.counts.update ?? 0} to update · {plan.counts.reuse ?? 0} to reuse
      </p>
      <p className={`alert ${plan.ready ? "success" : "warning"}`} role="status" data-testid="plan-ready">
        {plan.ready ? "Ready: nothing blocks publishing." : "Not ready yet."}
      </p>
      {plan.blockers.length > 0 && (
        <ul data-testid="plan-blockers">
          {plan.blockers.map((b) => (
            <li key={b.code} data-code={b.code}>
              <strong>{BLOCKER_LABEL[b.code] ?? b.code}.</strong> {b.detail}
            </li>
          ))}
        </ul>
      )}
      {plan.items.length > OPEN_FULLY_UP_TO && (
        <p className="hint" data-testid="plan-items-elsewhere">
          {plan.items.length} items: the review lists each of them.
        </p>
      )}
      {plan.items.length > 0 && plan.items.length <= OPEN_FULLY_UP_TO && (
        <table data-testid="plan-items">
          <caption className="visually-hidden">What publishing would do per item</caption>
          <thead>
            <tr>
              <th scope="col">Item</th>
              <th scope="col">Action</th>
              <th scope="col">Jira type</th>
              <th scope="col">Parent</th>
              <th scope="col">Blocked by</th>
            </tr>
          </thead>
          <tbody>
            {plan.items.map((i) => (
              <tr key={i.node_id} data-testid="plan-item" data-action={i.action}>
                <td>
                  {KIND_LABEL[i.kind]}: {i.title}
                </td>
                <td>
                  {i.action}
                  {i.jira_key ? ` ${i.jira_key}` : ""}
                </td>
                <td>{i.issue_type ?? "unknown"}</td>
                <td>{i.parent_jira_key ?? i.parent_ref ?? "none"}</td>
                <td>{i.blockers.map((b) => BLOCKER_LABEL[b.code] ?? b.code).join("; ") || "nothing"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}

export default async function BreakdownPage({
  params,
  searchParams,
}: {
  params: Promise<{ projectId: string }>;
  searchParams: Promise<{ node?: string; baseline?: string; removed?: string; open?: string; q?: string; after?: string; copied?: string; pages?: string; removed_after?: string; q_after?: string }>;
}) {
  const { projectId } = await params;
  const { node: selected, baseline: wanted, removed, q, after, copied, pages: pagesParam, removed_after: removedAfter, q_after: qAfter } = await searchParams;
  const here = `/projects/${projectId}/breakdown`;
  const api = await apiClient(here);
  const path = { params: { path: { project_id: projectId } } };
  const slim = { params: { path: { project_id: projectId }, query: { include_nodes: false } } };
  const [project, perms, tree, plan, drafts, reviews] = await Promise.all([
    read(api.GET("/v1/projects/{project_id}", path)),
    read(api.GET("/v1/projects/{project_id}/permissions/me", path)),
    read(api.GET("/v1/projects/{project_id}/breakdown", slim)),
    read(api.GET("/v1/projects/{project_id}/breakdown/plan", path)),
    read(api.GET("/v1/projects/{project_id}/requirements", path)),
    read(api.GET("/v1/projects/{project_id}/breakdown/reviews", path)),
  ]);
  if (project.problem?.status === 404 || project.problem?.status === 422) notFound();
  if (project.problem || tree.problem) {
    return (
      <main>
        <h1>Breakdown</h1>
        <ProblemAlert what="Could not open the breakdown" problem={(project.problem ?? tree.problem)!} retry={here} />
      </main>
    );
  }
  const p = project.data;
  let t: Tree = tree.data;
  // INPROOM-348: a small tree opens fully, as before; a large one loads its Epics first and opens on demand
  const lazy = t.node_count > OPEN_FULLY_UP_TO;
  if (!lazy && t.node_count > 0) {
    const full = await read(api.GET("/v1/projects/{project_id}/breakdown", path));
    if (full.data) t = full.data;
  }
  const nodes = (query: { parent?: string; q?: string; kind?: "epic" | "story" | "subtask"; removed?: boolean; cursor?: string; limit?: number }) =>
    read(api.GET("/v1/projects/{project_id}/breakdown/nodes", { params: { path: { project_id: projectId }, query } })).then((r) => r.data ?? { items: [], next_cursor: null });
  /** Every page of a list (INPROOM-350: never only the first). */
  const every = async (query: { parent?: string; kind?: "epic" | "story" | "subtask" }) => {
    const out: Row[] = [];
    let cursor: string | undefined;
    do {
      const r = await nodes({ ...query, limit: 500, ...(cursor ? { cursor } : {}) });
      out.push(...r.items);
      cursor = r.next_cursor ?? undefined;
    } while (cursor);
    return out;
  };
  const one = (id: string) =>
    read(api.GET("/v1/projects/{project_id}/breakdown/nodes/{node_id}", { params: { path: { project_id: projectId, node_id: id } } })).then((r) => r.data ?? null);
  const can = (perm: string) => !!perms.data?.permissions.includes(perm);
  // INPROOM-48: while a submission waits for a decision the tree is locked (the API answers TREE_IN_REVIEW)
  const inReview = (reviews.data ?? []).find((r) => r.awaiting_decision);
  const editable = can("project.requirements.edit") && p.status !== "ARCHIVED" && !inReview;
  const migration = t.mode === "MIGRATION";
  const ids = { project_id: projectId };
  const approved = (drafts.data?.items ?? []).filter((d) => d.status === "approved");
  const baselines: Baselines = [];
  for (const d of approved.slice(0, 20)) {
    const b = await read(
      api.GET("/v1/projects/{project_id}/requirements/{draft_id}/baseline", {
        params: { path: { project_id: projectId, draft_id: d.id } },
      }),
    );
    if (b.data) baselines.push({ id: b.data.id, draftId: d.id, title: d.title, count: b.data.requirements.length });
  }
  const draftOf = new Map(baselines.map((b) => [b.id, b.draftId]));
  const run = t.latest_run ?? null;
  const active = !!run && ACTIVE_RUN.includes(run.status);
  const busyRun = active && run ? run.id : null;
  // the tree as shown: everything (small), or the top level plus the children of each opened item (large)
  let byParent = childrenOf<TreeItem>(t.nodes);
  let open: string[] | null = null;
  let nextTop: string | null = null;
  const childPages: ChildPages = new Map();
  let picked: TreeItem | undefined = selected ? t.nodes.find((n) => n.id === selected) : undefined;
  if (lazy) {
    const wantedOpen = new Set((await searchParams).open?.split(",").filter(Boolean).slice(0, 50) ?? []);
    if (selected) {
      const row = await one(selected);
      picked = row ?? undefined;
      for (const step of row?.path ?? []) wantedOpen.add(step.id);
    }
    for (const id of new Set(t.suggestions.filter((s) => s.node_id).map((s) => s.node_id!))) {
      const row = await one(id); // what was proposed under an item shows under it, opened
      for (const step of [...(row?.path ?? []), ...(row ? [row] : [])]) wantedOpen.add(step.id);
    }
    const top = await nodes({ limit: 100, ...(after ? { cursor: after } : {}) });
    nextTop = top.next_cursor;
    byParent = new Map([[null, top.items]]);
    const from = new Map(
      (pagesParam ?? "").split(",").filter(Boolean).slice(0, 50).map((x) => x.split("~") as [string, string]).filter(([id, c]) => id && c && wantedOpen.has(id)),
    );
    for (const id of wantedOpen) {
      const kids = await nodes({ parent: id, limit: 200, ...(from.get(id) ? { cursor: from.get(id) } : {}) });
      byParent.set(id, kids.items);
      if (kids.next_cursor || from.get(id)) childPages.set(id, { from: from.get(id) ?? null, next: kids.next_cursor });
    }
    open = [...wantedOpen];
  }
  const query = [selected ? `node=${selected}` : "", after ? `after=${encodeURIComponent(after)}` : ""].filter(Boolean).map((x) => `${x}&`).join("");
  const found = q ? await nodes({ q, limit: 50, ...(qAfter ? { cursor: qAfter } : {}) }) : null;
  const gone = editable ? await nodes({ removed: true, limit: 100, ...(removedAfter ? { cursor: removedAfter } : {}) }) : null;
  const epics = editable ? await every({}) : [];
  const stories = editable ? await every({ kind: "story" }) : [];
  const children = t.suggestions.filter((s) => s.kind === "child");
  const proposedUnder = new Map<string | null, Suggestion[]>();
  const byProposed = new Map<string | null, Suggestion[]>();
  for (const s of children) {
    if (s.parent_suggestion_id) byProposed.set(s.parent_suggestion_id, [...(byProposed.get(s.parent_suggestion_id) ?? []), s]);
    else proposedUnder.set(s.node_id ?? null, [...(proposedUnder.get(s.node_id ?? null) ?? []), s]);
  }
  const node = picked;
  // what goes with a removal, and the siblings for "Move up" and "Move down"
  let below: TreeItem[] = [];
  let siblings: TreeItem[] = [];
  if (node && editable) {
    if (!lazy) {
      below = belowOf(t.nodes, node.id);
      siblings = byParent.get(node.parent_id ?? null) ?? [];
    } else {
      let level = [node.id];
      while (level.length) {
        const next: TreeItem[] = [];
        for (const id of level) next.push(...(await every({ parent: id })));
        below.push(...next);
        level = next.filter((n) => (n.child_count ?? 0) > 0).map((n) => n.id);
      }
      siblings = await every(node.parent_id ? { parent: node.parent_id } : {});
    }
  }
  const patches = node ? t.suggestions.filter((s) => s.kind === "patch" && s.node_id === node.id) : [];
  const m = (node?.match ?? null) as Match | null;
  const defaultBaseline = wanted ?? t.coverage?.baseline_id ?? baselines[0]?.id ?? "";

  return (
    <main className="breakdown">
      <Poll active={active} />
      <h1>Breakdown</h1>
      <p className="crumbs">
        <Link href="/workspaces">Workspaces</Link> / <Link href={`/projects/${p.id}`}>{p.name}</Link> / Breakdown
      </p>
      <p className="hint" data-testid="breakdown-facts">
        {migration ? "Migration project: every Epic and Story is matched with the existing Jira issues first." : "New project."}{" "}
        {t.target ? `Target: ${t.target.name} (${t.target.jira_key}).` : "No Jira project is chosen yet."} AI only suggests:
        nothing changes until you accept it, and nothing is written to Jira here.
      </p>

      {Number(removed) > 0 && (
        <p className="alert success" role="status" data-testid="removed">
          {Number(removed) === 1 ? "The item was removed." : `${Number(removed)} items were removed.`} Nothing changed in Jira. An approval from before needs a new review.
        </p>
      )}

      {Number(copied) > 0 && (
        <p className="alert success" role="status" data-testid="copied">
          Copied as {Number(copied) === 1 ? "a new draft" : `${Number(copied)} new drafts`}: this is the copy. Nothing changed in Jira.
        </p>
      )}

      {inReview && (
        <p className="alert warning" role="status" data-testid="locked-banner">
          Locked: submission {inReview.submission} is in review. Nothing here can change until it is decided.{" "}
          <Link href={`${here}/review?review=${inReview.id}`}>Open the review</Link>
        </p>
      )}
      {(reviews.data?.length ?? 0) > 0 && !inReview && (
        <p className="hint" data-testid="review-link">
          <Link href={`${here}/review`}>Review and approval</Link>: {REVIEW_STATUS[reviews.data![0].status]?.toLowerCase()} (submission {reviews.data![0].submission}).
          {reviews.data![0].status === "approved" && (
            <>
              {" "}
              <Link href={`${here}/publish`} data-testid="publish-link">
                Publish to Jira
              </Link>
            </>
          )}
        </p>
      )}

      {t.node_count > 0 && (
        <p className="hint" data-testid="trace-link">
          <Link href={`${here}/trace`}>Traceability</Link>: from each requirement to its Jira issues, and what changed in Jira since.
        </p>
      )}

      {run && (
        <section className="card" aria-labelledby="run" data-testid="run" data-run-id={run.id}>
          <h2 id="run">Latest run: {ACTION_LABEL[run.action] ?? run.action}</h2>
          <p role="status" data-testid="run-status" data-status={run.status}>
            {RUN_LABEL[run.status]}
            {run.progress.total ? ` (${run.progress.done ?? 0} of ${run.progress.total} steps)` : ""}
          </p>
          {run.error && (
            <p className="alert error" role="alert" data-testid="run-error">
              {String(run.error.message ?? run.error.code)}. {nextStep(String(run.error.code))}
              {run.error.retryable ? " Retrying is safe: what was already suggested stays." : ""}
            </p>
          )}
          {Array.isArray(run.progress.excluded) && run.progress.excluded.length > 0 && (
            <p className="hint" data-testid="run-excluded">
              {run.progress.excluded.length} requirement(s) were left out: their sources are not visible to the person who started the run.
            </p>
          )}
        </section>
      )}

      <div className="grid">
        <div className="stack-col">
          {editable && (
            <section className="card" aria-labelledby="generate">
              <h2 id="generate">Generate</h2>
              {baselines.length ? (
                <>
                  <Form action={startRun} testId="generate" submitLabel="Generate suggestions" hidden={{ ...ids, action: "generate" }} disabled={active}>
                    <Choice name="baseline_id" label="Approved requirements baseline" options={baselines.map((b) => [b.id, `${b.title} (${b.count} requirements)`])} fallback={defaultBaseline} />
                    <label className="check">
                      <input type="checkbox" name="include_subtasks" /> Propose Subtasks for each Story too
                    </label>
                  </Form>
                  {t.node_count > 0 && (
                    <Form action={startRun} testId="suggest-missing" submitLabel="Suggest what is missing" hidden={{ ...ids, action: "suggest_missing" }} disabled={active}>
                      <Choice name="baseline_id" label="Baseline to cover" options={baselines.map((b) => [b.id, b.title])} fallback={defaultBaseline} />
                    </Form>
                  )}
                </>
              ) : (
                <p className="hint" data-testid="no-baseline">
                  No approved requirements baseline yet. <Link href={`/projects/${p.id}/requirements`}>Approve one under Requirements</Link>, or add Epics by hand below.
                </p>
              )}
              {migration && t.node_count > 0 && (
                <Form action={startRun} testId="match-all" submitLabel="Match with Jira" hidden={{ ...ids, action: "match" }} disabled={active} />
              )}
            </section>
          )}

          {t.coverage && (
            <section className="card" aria-labelledby="coverage" data-testid="coverage">
              <h2 id="coverage">Requirement coverage</h2>
              <p>
                {t.coverage.requirements.filter((r) => r.covered).length} of {t.coverage.requirements.length} requirements are delivered by a Story or Subtask.
              </p>
              <ul>
                {t.coverage.requirements
                  .filter((r) => !r.covered)
                  .map((r) => (
                    <li key={String(r.n)} data-testid="uncovered">
                      {String(r.n)}. {String(r.text)}
                    </li>
                  ))}
              </ul>
            </section>
          )}

          <section className="card" aria-labelledby="tree">
            <h2 id="tree">Tree</h2>
            {t.node_count > 0 && (
              <form method="get" action={here} className="row" role="search" data-testid="search">
                <label>
                  Find an item <input type="search" name="q" defaultValue={q ?? ""} maxLength={200} />
                </label>
                <button type="submit">Find</button>
              </form>
            )}
            {found && <SearchResults q={q!} rows={found.items} here={here} next={found.next_cursor} later={!!qAfter} />}
            {lazy && (
              <p className="hint" data-testid="lazy">
                {t.node_count} items: open an item to see what is below it, or find it by name or Jira key.
              </p>
            )}
            {t.node_count === 0 && !proposedUnder.get(null)?.length && <p className="hint">Nothing yet: generate from a baseline or add an Epic.</p>}
            <Nodes
              open={open}
              query={query}
              rows={byParent.get(null) ?? []}
              byParent={byParent}
              proposedUnder={proposedUnder}
              byProposed={byProposed}
              selected={selected}
              here={here}
              ids={ids}
              editable={editable}
              busyRun={busyRun}
              pages={childPages}
            />
            {(nextTop || after) && (
              <p className="row" data-testid="top-pages">
                {after && <Link href={here}>First Epics</Link>}
                {nextTop && <Link href={`${here}?after=${encodeURIComponent(nextTop)}`}>Next Epics</Link>}
              </p>
            )}
            <Proposed rows={proposedUnder.get(null) ?? []} byParent={byProposed} ids={ids} editable={editable} busyRun={busyRun} />
            {editable && (
              <Form action={addNode} testId="add-epic" submitLabel="Add Epic" hidden={{ ...ids, kind: "epic" }}>
                <Field name="title" label="Epic title" required maxLength={300} />
                <Field name="description" label="What it is about (optional, kept as you wrote it)" rows={2} maxLength={20000} />
              </Form>
            )}
          </section>
          {editable && t.node_count > 0 && <BulkBar targets={[...epics, ...stories]} ids={ids} disabled={active} />}
          {editable && gone && <RemovedList rows={gone.items} ids={ids} disabled={active} here={here} next={gone.next_cursor} later={!!removedAfter} />}
        </div>

        <div className="stack-col">
          {node ? (
            <section className="card" aria-labelledby="node" data-testid="node-panel">
              <h2 id="node">
                {KIND_LABEL[node.kind]}: {node.title}
              </h2>
              <p className="hint">
                {ORIGIN_LABEL[node.origin]} · revision {node.revision}
                {node.jira_key ? ` · Jira ${node.jira_key}` : ""}
              </p>
              {node.withheld && (
                <p className="alert warning" role="note" data-testid="node-withheld">
                  {node.withheld_reason}. What you wrote stays visible; regenerate to use the current sources.
                </p>
              )}
              {node.original_description && (
                <div data-testid="original-description">
                  <h3>As the author wrote it</h3>
                  <blockquote>{node.original_description}</blockquote>
                </div>
              )}
              {node.validation.length > 0 && (
                <ul className="alert warning" data-testid="validation">
                  {node.validation.map((v, i) => (
                    <li key={i}>
                      <strong>{BLOCKER_LABEL[v.code] ?? v.code}.</strong> {v.detail}
                    </li>
                  ))}
                </ul>
              )}
              <Fields fields={node.fields} testId="node-fields" />
              {node.source_refs.length > 0 && (
                <section data-testid="node-sources">
                  <h3>Sources</h3>
                  <ul className="links">
                    {node.source_refs.map((r, i) => {
                      const draft = draftOf.get(String(r.baseline_id));
                      return (
                        <li key={i}>
                          {draft ? (
                            <Link href={`/projects/${p.id}/requirements/${draft}#approval`}>Baseline requirement {String(r.requirement_n)}</Link>
                          ) : (
                            `Requirement ${String(r.requirement_n)}`
                          )}
                        </li>
                      );
                    })}
                  </ul>
                </section>
              )}

              {patches.map((s) => {
                const pl = s.payload as { before: Record<string, unknown>; after: Record<string, unknown>; human_fields?: string[] };
                const human = new Set(pl.human_fields ?? []);
                return (
                  <section key={s.id} data-testid="patch" aria-label="Suggested changes">
                    <h3>Suggested changes</h3>
                    {s.stale && (
                      <p className="alert warning" role="note" data-testid="patch-stale">
                        The item changed after this was suggested: regenerate to compare with the current version.
                      </p>
                    )}
                    {editable && !s.stale && (
                      <Form action={decideSuggestion} testId="patch-accept" submitLabel="Accept the chosen changes" hidden={{ ...ids, suggestion_id: s.id, version: s.version, action: "accept", kind: "patch" }}>
                        <table>
                          <caption className="visually-hidden">Before and after, per field</caption>
                          <thead>
                            <tr>
                              <th scope="col">Use</th>
                              <th scope="col">Field</th>
                              <th scope="col">Now</th>
                              <th scope="col">Suggested</th>
                            </tr>
                          </thead>
                          <tbody>
                            {Object.keys(pl.after).map((k) => (
                              <tr key={k} data-testid="patch-field" data-field={k} data-human={human.has(k) || undefined}>
                                <td>
                                  <input type="checkbox" name="field" value={k} defaultChecked={!human.has(k)} aria-label={`Use the suggested ${fieldLabel(k).toLowerCase()}`} />
                                </td>
                                <th scope="row" className="field-name">
                                  {fieldLabel(k)}
                                  {human.has(k) && <span className="chip warning"> you wrote this</span>}
                                </th>
                                <td>
                                  <Fields fields={{ [k]: pl.before[k] }} testId="patch-before" />
                                </td>
                                <td>
                                  <Fields fields={{ [k]: pl.after[k] }} testId="patch-after" />
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </Form>
                    )}
                    {editable && (
                      <Form action={decideSuggestion} testId="patch-reject" submitLabel="Reject all changes" hidden={{ ...ids, suggestion_id: s.id, version: s.version, action: "reject", kind: "patch" }} danger />
                    )}
                  </section>
                );
              })}

              {migration && node.kind !== "subtask" && (
                <section data-testid="match-panel" aria-labelledby="match">
                  <h3 id="match">Jira match</h3>
                  {m?.classification ? (
                    <>
                      <p data-testid="match-classification" data-classification={m.classification}>
                        <strong>{MATCH_LABEL[m.classification] ?? m.classification}</strong>
                        {m.issue ? `: ${m.issue.key} “${m.issue.summary}” (${m.issue.type}, ${m.issue.status})` : ""}
                      </p>
                      {m.reasons?.length ? (
                        <ul>
                          {m.reasons.map((r, i) => (
                            <li key={i}>{r}</li>
                          ))}
                        </ul>
                      ) : null}
                      {m.differences?.length ? <p className="hint">Differs in: {m.differences.join(", ")}</p> : null}
                      {m.decision && (
                        <p className="alert success" role="status" data-testid="match-decision">
                          Decided: {DECISION_LABEL[m.decision] ?? m.decision}
                          {m.reason ? ` (${m.reason})` : ""}
                        </p>
                      )}
                    </>
                  ) : (
                    <p className="hint">Not matched yet.</p>
                  )}
                  {editable && (
                    <>
                      {(m?.candidates?.length ?? 0) > 0 && (
                        <Form action={decideMatch} testId="match-decide" submitLabel="Decide" hidden={{ ...ids, node_id: node.id, version: node.version }}>
                          <Choice
                            name="decision"
                            label="Decision"
                            options={Object.entries(DECISION_LABEL)}
                            fallback={m?.classification === "update" ? "update" : m?.classification === "create" ? "create_anyway" : "reuse"}
                          />
                          <Choice name="jira_key" label="Jira issue" options={(m?.candidates ?? []).map((k) => [k, k])} fallback={m?.jira_key ?? m?.candidates?.[0] ?? ""} />
                          <Field name="reason" label="Reason (needed to create anyway)" rows={2} maxLength={2000} />
                        </Form>
                      )}
                      <Form action={startRun} testId="match-one" submitLabel="Match this again" hidden={{ ...ids, action: "match", node_id: node.id }} disabled={active} />
                    </>
                  )}
                </section>
              )}

              {editable && (
                <>
                  <h3>Work on it</h3>
                  <div className="row">
                    {CHILD_OF[node.kind] && (
                      <Form action={startRun} testId="expand" submitLabel={`Expand into ${CHILD_OF[node.kind] === "story" ? "Stories" : "Subtasks"}`} hidden={{ ...ids, action: "expand", node_id: node.id }} disabled={active} className="inline" />
                    )}
                    <Form action={startRun} testId="regenerate" submitLabel="Regenerate" hidden={{ ...ids, action: "regenerate", node_id: node.id }} disabled={active} className="inline" />
                  </div>
                  <Form action={editNode} testId="edit-node" submitLabel="Save" hidden={{ ...ids, node_id: node.id, version: node.version, "was:title": node.title, ...Object.fromEntries(TEXT_FIELDS.map(([k]) => [`was:${k}`, asText(node.fields[k])])), ...Object.fromEntries(LIST_FIELDS.map(([k]) => [`was:${k}`, asLines(node.fields[k])])) }}>
                    <Conflict reload={`${here}?node=${node.id}`} />
                    <Field name="title" label="Title" fallback={node.title} required maxLength={300} />
                    {TEXT_FIELDS.map(([k, label]) => (
                      <Field key={k} name={`field:${k}`} label={label} fallback={asText(node.fields[k])} rows={3} />
                    ))}
                    {LIST_FIELDS.map(([k, label]) => (
                      <Field key={k} name={`list:${k}`} label={`${label} (one per line)`} fallback={asLines(node.fields[k])} rows={3} />
                    ))}
                  </Form>
                  {CHILD_OF[node.kind] && (
                    <Form action={addNode} testId="add-child" submitLabel={`Add ${KIND_LABEL[CHILD_OF[node.kind]!]}`} hidden={{ ...ids, kind: CHILD_OF[node.kind]!, parent_id: node.id }}>
                      <Field name="title" label={`${KIND_LABEL[CHILD_OF[node.kind]!]} title`} required maxLength={300} />
                      <Field name="description" label="What it is about (optional)" rows={2} maxLength={20000} />
                    </Form>
                  )}
                  <MoveItem
                    node={node}
                    parents={node.kind === "story" ? epics : node.kind === "subtask" ? stories : []}
                    siblings={siblings}
                    ids={ids}
                    here={here}
                    disabled={active}
                  />
                  <RemoveItem node={node} below={below} ids={ids} disabled={active} />
                </>
              )}
            </section>
          ) : (
            <section className="card">
              <p className="hint">Choose an item in the tree to see and edit its specification.</p>
            </section>
          )}
          {plan.data && (
            <p data-testid="to-review">
              <Link href={`${here}/review`}>{can("project.requirements.edit") ? "Submit for approval" : "See the review"}</Link>: approvers see exactly what publishing would send to Jira.
            </p>
          )}
          {plan.data ? <Plan plan={plan.data} /> : plan.problem && <ProblemAlert what="Could not compute the write plan" problem={plan.problem} retry={here} />}
        </div>
      </div>
    </main>
  );
}
