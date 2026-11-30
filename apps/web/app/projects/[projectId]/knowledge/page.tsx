import Link from "next/link";
import { notFound } from "next/navigation";

import { Browse } from "@/components/knowledge/Browse";
import { Graph, PAGE_ROWS, pageOf, rowsOf, SupportingDocuments } from "@/components/knowledge/Graph";
import { Inspector, type ProvenanceRecord } from "@/components/knowledge/Inspector";
import { ProblemAlert } from "@/components/knowledge/ProblemAlert";
import { SearchForm, SearchResults } from "@/components/knowledge/Search";
import type { components } from "@/lib/api-schema";
import { apiClient, type Problem } from "@/lib/api";
import { BROWSE_KINDS, decodeItem, explorerHref, parseState, type ExplorerState, type ItemRef } from "@/lib/knowledge";
import { read, type Read } from "@/lib/read";

export const dynamic = "force-dynamic";

const SNAPSHOTS = 10; // per page

const positive = (v?: string) => (/^[1-9]\d{0,8}$/.test(v ?? "") ? Number(v) : undefined);

/** indexedAt: null = not indexed yet; undefined = could not be read. */
type Inspected = { record: ProvenanceRecord; indexedAt?: string | null; indexProblem?: Problem } | { problem: Problem };
type Selected = Inspected | null;

/** Knowledge Explorer (UX-04 / INPROOM-36): browse, search and inspect the project's knowledge. Every
 * selection is a URL; the API decides what is visible - the page never shows what it would not serve. */
export default async function KnowledgeExplorer({
  params,
  searchParams,
}: {
  params: Promise<{ projectId: string }>;
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const { projectId } = await params;
  const state = parseState(await searchParams);
  const kind = BROWSE_KINDS.some((k) => k.kind === state.kind) ? state.kind! : "upload";
  const api = await apiClient(`/projects/${projectId}/knowledge`);
  const path = { params: { path: { project_id: projectId } } };
  const [project, sync, items, snapshots] = await Promise.all([
    read(api.GET("/v1/projects/{project_id}", path)),
    read(api.GET("/v1/projects/{project_id}/sources/sync-status", path)),
    read(api.GET("/v1/projects/{project_id}/content", {
      params: {
        path: { project_id: projectId },
        query: { kind: kind as "upload", visible: true, sort: "title", limit: 25, cursor: state.cursor },
      },
    })),
    read(api.GET("/v1/projects/{project_id}/memory/snapshots", {
      params: { path: { project_id: projectId }, query: { limit: SNAPSHOTS, before: positive(state.before) } },
    })),
  ]);
  const retry = explorerHref(projectId, state);
  if (project.problem) {
    if (project.problem.status === 404 || project.problem.status === 422) notFound();
    return (
      <main className="explorer">
        <h1>Knowledge Explorer</h1>
        <ProblemAlert what="Could not open the project" problem={project.problem} retry={retry} />
      </main>
    );
  }
  const p = project.data;

  const search = state.q?.trim() ? await runSearch(api, projectId, state) : null;
  const graph = state.node || state.item ? await relate(api, projectId, state) : null;
  // A node without an item of its own (a component, an owner) has no source evidence to inspect.
  const ref = decodeItem(state.item) ?? graph?.detail?.node.items[0] ?? null;
  let selected: Selected = null;
  if (ref) selected = await inspect(api, projectId, ref, Number(state.seq));

  const support = graph?.trace && (
    <>
      {graph.trace.problem ? (
        <section aria-labelledby="supporting" data-testid="supporting-documents">
          <h3 id="supporting">Supporting documents</h3>
          <ProblemAlert what="Could not trace supporting documents" problem={graph.trace.problem} retry={retry} />
        </section>
      ) : (
        <SupportingDocuments projectId={projectId} state={state} trace={graph.trace.data} />
      )}
    </>
  );

  return (
    <main className={`explorer ${state.density === "compact" ? "compact" : ""}`}>
      <h1>Knowledge Explorer</h1>
      <p className="crumbs">
        <Link href="/workspaces">Workspaces</Link> / <Link href={`/projects/${p.id}`}>{p.name}</Link> / Knowledge
        <span className="density">
          {" · "}
          <Link href={explorerHref(projectId, state, { density: state.density === "compact" ? undefined : "compact" })}>
            {state.density === "compact" ? "Comfortable density" : "Compact density"}
          </Link>
        </span>
      </p>
      <div className="panes">
        <details className="pane browse" open>
          <summary>Browse sources</summary>
          <nav aria-label="Browse knowledge" className="pane-body">
            <Browse
              projectId={projectId}
              state={{ ...state, kind }}
              sync={sync}
              items={items}
              snapshots={snapshots}
            />
          </nav>
        </details>
        <section className="pane work" aria-labelledby="work-title" data-testid="work-area">
          <h2 id="work-title">Search</h2>
          <SearchForm projectId={projectId} state={state} />
          {search === null ? (
            <p className="empty">Search with words, “phrases” and -exclusions, or choose an item in Browse.</p>
          ) : search.problem ? (
            <ProblemAlert what="Search failed" problem={search.problem} retry={retry} />
          ) : (
            <SearchResults projectId={projectId} state={state} result={search.data} />
          )}
          {graph?.problem && <ProblemAlert what="Could not show relationships" problem={graph.problem} retry={retry} />}
          {graph?.freshnessProblem && (
            <ProblemAlert what="Could not read the freshness of these links" problem={graph.freshnessProblem} retry={retry} />
          )}
          {graph?.detail && (
            <Graph projectId={projectId} state={{ ...state, node: graph.detail.node.key }} detail={graph.detail} freshness={graph.freshness} />
          )}
          {graph && !graph.detail && !graph.problem && (
            <p className="empty" data-testid="graph-pending">
              Relationships for this item are not extracted yet. They appear after the next background run.
            </p>
          )}
        </section>
        <details className="pane inspector" open>
          <summary>Inspector</summary>
          <aside aria-labelledby="inspector-title" className="pane-body" aria-live="polite">
            {selected === null ? (
              <>
                <h2 id="inspector-title">Inspector</h2>
                <p className="empty" data-testid="inspector-empty">
                  Select an item to see its canonical revision, freshness and access scope.
                </p>
                {support}
              </>
            ) : "problem" in selected ? (
              <>
                <h2 id="inspector-title">Inspector</h2>
                <ProblemAlert what="Could not inspect this item" problem={selected.problem} retry={retry} />
                {support}
              </>
            ) : (
              <Inspector record={selected.record} indexedAt={selected.indexedAt}>
                {selected.indexProblem && (
                  <ProblemAlert what="Could not read when this was indexed" problem={selected.indexProblem} retry={retry} />
                )}
                {support}
              </Inspector>
            )}
          </aside>
        </details>
      </div>
    </main>
  );
}

type Api = Awaited<ReturnType<typeof apiClient>>;

type Related = {
  detail?: components["schemas"]["NodeDetail"];
  trace?: Read<components["schemas"]["Trace"]>;
  freshnessProblem?: Problem;
  freshness: Record<number, string>;
  problem?: Problem;
};

/** The selected node (or the selected item's own node): its links, and the documents that support it. */
async function relate(api: Api, projectId: string, state: ExplorerState): Promise<Related> {
  const path = { project_id: projectId };
  let key = state.node;
  const ref = decodeItem(state.item);
  if (!key && ref) {
    const query = { source_id: ref.source_id, external_id: ref.external_id, limit: 1 };
    const own = await read(api.GET("/v1/projects/{project_id}/graph/nodes", { params: { path, query } }));
    if (own.problem) return { freshness: {}, problem: own.problem };
    key = own.data.items[0]?.key;
  }
  if (!key) return { freshness: {} };
  const [node, trace] = await Promise.all([
    read(api.GET("/v1/projects/{project_id}/graph/nodes/{key}", { params: { path: { ...path, key } } })),
    read(api.GET("/v1/projects/{project_id}/graph/trace", { params: { path, query: { key } } })),
  ]);
  if (node.problem) {
    // The same missing node is reported once, not again by the trace.
    return { freshness: {}, problem: node.problem, trace: node.problem.status === 404 ? undefined : trace };
  }
  // Freshness of the item stating each link, for the rows on this page only.
  const rows = rowsOf(node.data, state.sort);
  const start = (pageOf(state, rows.length) - 1) * PAGE_ROWS;
  const cited = rows.slice(start, start + PAGE_ROWS).flatMap((r) => {
    const c = r.edge.evidence.find((ev) => ev.citation)?.citation as Record<string, unknown> | undefined;
    return c ? [{ id: r.edge.id, c: { kind: c.kind, source_id: c.source_id, external_id: c.external_id, seq: c.seq } }] : [];
  });
  const freshness: Record<number, string> = {};
  let freshnessProblem: Problem | undefined;
  if (cited.length > 0) {
    const resolved = await read(
      api.POST("/v1/projects/{project_id}/provenance/resolve", { params: { path }, body: { citations: cited.map((x) => x.c) } }),
    );
    freshnessProblem = resolved.problem;
    cited.forEach((x, i) => {
      const record = resolved.data?.results[i]?.record as unknown as ProvenanceRecord | null | undefined;
      freshness[x.id] = record?.freshness.status ?? "unknown";
    });
  }
  return { detail: node.data, trace, freshness, freshnessProblem };
}

/** Hybrid retrieval (INPROOM-33) with the form's filters. */
async function runSearch(api: Api, projectId: string, state: ExplorerState) {
  const kinds = BROWSE_KINDS.some((k) => k.kind === state.kinds) ? [state.kinds as "upload"] : undefined;
  return read(
    api.POST("/v1/projects/{project_id}/knowledge/retrieve", {
      params: { path: { project_id: projectId } },
      body: {
        query: state.q!.trim().slice(0, 2000),
        mode: (["hybrid", "keyword", "semantic"].includes(state.mode ?? "") ? state.mode : "hybrid") as "hybrid",
        top_k: 20,
        kinds,
        max_age_days: ["1", "7", "30", "365"].includes(state.days ?? "") ? Number(state.days) : undefined,
        exclude_stale: state.fresh === "1",
        include_unsupported: false,
        max_per_document: 3,
      },
    }),
  );
}

/** Provenance of the cited revision (else the current one), and when it was indexed for search. */
async function inspect(api: Api, projectId: string, ref: ItemRef, cited: number): Promise<Inspected> {
  const item = { project_id: projectId, kind: ref.kind as "upload", source_id: ref.source_id, external_id: ref.external_id };
  const detail = await read(
    api.GET("/v1/projects/{project_id}/content/{kind}/{source_id}/{external_id}", { params: { path: item } }),
  );
  if (detail.problem) return { problem: detail.problem };
  const seq = Number.isInteger(cited) && cited > 0 ? cited : detail.data.current?.seq;
  if (!seq) return { problem: { status: 409, code: "NO_CURRENT_REVISION", title: "No current revision" } };
  const [resolved, derived] = await Promise.all([
    read(
      api.POST("/v1/projects/{project_id}/provenance/resolve", {
        params: { path: { project_id: projectId } },
        body: { citations: [{ kind: ref.kind, source_id: ref.source_id, external_id: ref.external_id, seq }] },
      }),
    ),
    read(
      api.GET("/v1/projects/{project_id}/content/{kind}/{source_id}/{external_id}/revisions/{seq}/derivatives", {
        params: { path: { ...item, seq } },
      }),
    ),
  ]);
  if (resolved.problem) return { problem: resolved.problem };
  const result = resolved.data.results[0];
  if (!result?.record) {
    const { code, detail: why } = result?.error ?? { code: "NOT_RESOLVED", detail: "The API returned no record." };
    return { problem: { status: 409, code, title: "This item cannot be shown", detail: why } };
  }
  const record = result.record as unknown as ProvenanceRecord;
  if (derived.problem) return { record, indexProblem: derived.problem };
  const chunks = derived.data.items.find((d) => d.producer === "chunks" && d.status === "READY");
  return { record, indexedAt: chunks?.built_at ?? null };
}
