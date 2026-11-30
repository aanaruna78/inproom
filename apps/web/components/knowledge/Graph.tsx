import Link from "next/link";

import type { components } from "@/lib/api-schema";
import { encodeItem, explorerHref, HEALTH_CHIP, type ExplorerState } from "@/lib/knowledge";

type Detail = components["schemas"]["NodeDetail"];
type Edge = components["schemas"]["Edge"];
type Trace = components["schemas"]["Trace"];

export const MAX_DRAWN = 24;
export const PAGE_ROWS = 20;

const SORTS: Record<string, (e: Row) => string | number> = {
  kind: (e) => e.edge.kind,
  node: (e) => e.label,
  origin: (e) => e.edge.origin,
  confidence: (e) => -e.edge.confidence,
};

export type Row = { edge: Edge; other: string; label: string; out: boolean };

/** Every link of the node, from its point of view, in the requested order (total: ties break by key). */
export function rowsOf(detail: Detail, sort?: string): Row[] {
  const row = (edge: Edge, out: boolean): Row => {
    const other = out ? edge.to_key : edge.from_key;
    return { edge, other, label: detail.neighbours[other]?.label || other, out };
  };
  const rows = [...detail.outgoing.map((e) => row(e, true)), ...detail.incoming.map((e) => row(e, false))];
  const by = SORTS[sort ?? ""] ?? SORTS.confidence;
  return rows.sort((a, b) => {
    const [x, y] = [by(a), by(b)];
    return x < y ? -1 : x > y ? 1 : a.other < b.other ? -1 : a.other > b.other ? 1 : a.edge.id - b.edge.id;
  });
}

const short = (s: string, n = 22) => (s.length > n ? `${s.slice(0, n - 1)}…` : s);

export function nodeHref(projectId: string, state: ExplorerState, key: string) {
  return explorerHref(projectId, state, { node: key, item: undefined, seq: undefined, edges: undefined });
}

/** The neighbourhood as a picture. The table below holds the same links, in full. */
function Picture({ projectId, state, detail, rows }: { projectId: string; state: ExplorerState; detail: Detail; rows: Row[] }) {
  const first = new Map<string, Row>();
  for (const r of rows) if (!first.has(r.other)) first.set(r.other, r);
  const drawn = [...first.values()].slice(0, MAX_DRAWN);
  // Two columns either side of the item: labels never overlap, whatever the number of neighbours.
  const perSide = Math.ceil(drawn.length / 2);
  const [w, h] = [640, Math.max(140, perSide * 38 + 20)];
  const at = (i: number) => {
    const left = i % 2 === 0;
    const inColumn = left ? perSide : drawn.length - perSide;
    return { x: left ? 97 : w - 97, y: Math.round(((Math.floor(i / 2) + 0.5) * h) / inColumn) };
  };
  const style = (e: Edge) => (e.origin === "manual" ? "manual" : e.status === "confirmed" ? "confirmed" : e.origin);
  return (
    <figure className="graph" data-testid="graph-picture">
      <svg viewBox={`0 0 ${w} ${h}`} role="group" aria-label={`Relationships of ${detail.node.label}. The table below lists every link.`}>
        {drawn.map((r, i) => (
          <line key={r.other} x1={w / 2 + (i % 2 ? 90 : -90)} y1={h / 2} x2={at(i).x + (i % 2 ? -95 : 95)} y2={at(i).y} className={`edge ${style(r.edge)}`} />
        ))}
        {drawn.map((r, i) => {
          const { x, y } = at(i);
          const body = (
            <>
              <title>{`${r.label} (${r.edge.kind}, ${r.edge.origin})`}</title>
              <rect x={x - 95} y={y - 15} width={190} height={30} rx={8} />
              <text x={x} y={y + 5} textAnchor="middle">{short(r.label, 24)}</text>
            </>
          );
          return r.edge.unresolved ? (
            <g key={r.other} className="node unresolved">{body}</g>
          ) : (
            <a key={r.other} href={nodeHref(projectId, state, r.other)} className="node" data-testid="graph-node" aria-label={`${r.label}, ${r.edge.kind}, ${r.edge.origin}`}>
              {body}
            </a>
          );
        })}
        <g className="node centre">
          <rect x={w / 2 - 90} y={h / 2 - 18} width={180} height={36} rx={10} />
          <text x={w / 2} y={h / 2 + 5} textAnchor="middle">{short(detail.node.label, 23)}</text>
        </g>
      </svg>
      <figcaption className="hint">
        Solid: stated by the source or confirmed. Dashed: inferred from text. Dotted: added by a person.
        {first.size > drawn.length && (
          <strong data-testid="graph-more"> {first.size - drawn.length} more are listed in the table.</strong>
        )}
      </figcaption>
    </figure>
  );
}

export function Graph({
  projectId,
  state,
  detail,
  freshness,
}: {
  projectId: string;
  state: ExplorerState;
  detail: Detail;
  /** Freshness of the item stating each edge on this page, by edge id. */
  freshness: Record<number, string>;
}) {
  const rows = rowsOf(detail, state.sort);
  const tableOnly = state.view === "table";
  const page = pageOf(state, rows.length);
  const shown = rows.slice((page - 1) * PAGE_ROWS, page * PAGE_ROWS);
  const pages = Math.max(1, Math.ceil(rows.length / PAGE_ROWS));
  const head = (sort: string, text: string) => {
    const active = (state.sort ?? "confidence") === sort;
    return (
      <th scope="col" aria-sort={active ? (sort === "confidence" ? "descending" : "ascending") : undefined}>
        <Link href={explorerHref(projectId, state, { sort, edges: undefined })}>{text}</Link>
      </th>
    );
  };
  return (
    <section aria-labelledby="graph-title" data-testid="graph">
      <h2 id="graph-title">Relationships of {detail.node.label}</h2>
      {rows.length === 0 ? (
        <p className="empty" data-testid="graph-empty">
          Nothing is linked to this item yet. Links appear once the items it mentions, or that mention it, are synced.
        </p>
      ) : (
        <>
          <p>
            <Link href={explorerHref(projectId, state, { view: tableOnly ? undefined : "table" })} data-testid="view-toggle">
              {tableOnly ? "Show the graph" : "Table view"}
            </Link>
          </p>
          {!tableOnly && <Picture projectId={projectId} state={state} detail={detail} rows={rows} />}
          <div className="table-scroll" tabIndex={0} role="region" aria-label="Links table">
            <table data-testid="edge-table">
              <caption className="hint">
                {rows.length} link{rows.length === 1 ? "" : "s"}, page {page} of {pages}
              </caption>
              <thead>
                <tr>
                  {head("kind", "Link")}
                  {head("node", "Item")}
                  {head("origin", "Known by")}
                  {head("confidence", "Confidence")}
                  <th scope="col">Freshness</th>
                  <th scope="col">Evidence</th>
                </tr>
              </thead>
              <tbody>
                {shown.map((r) => (
                  <tr key={`${r.edge.id}-${r.out}`} data-testid="edge-row">
                    <td>{r.out ? `${r.edge.kind} →` : `← ${r.edge.kind}`}</td>
                    <td>
                      {r.edge.unresolved ? (
                        <>
                          {r.label} <span className="hint">(not in this project)</span>
                        </>
                      ) : (
                        <Link href={nodeHref(projectId, state, r.other)}>{r.label}</Link>
                      )}
                    </td>
                    <td>
                      {r.edge.origin}
                      {r.edge.status === "confirmed" && r.edge.origin !== "manual" ? ", confirmed" : ""}
                    </td>
                    <td>{r.edge.confidence.toFixed(2)}</td>
                    <td>{freshness[r.edge.id] ?? "n/a"}</td>
                    <td>{evidenceText(r.edge)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {pages > 1 && (
            <p className="pager">
              {page > 1 && <Link href={explorerHref(projectId, state, { edges: String(page - 1) })}>Previous links</Link>}
              {page > 1 && page < pages && " · "}
              {page < pages && (
                <Link href={explorerHref(projectId, state, { edges: String(page + 1) })} data-testid="edges-next">
                  Next links
                </Link>
              )}
            </p>
          )}
        </>
      )}
    </section>
  );
}

export function pageOf(state: ExplorerState, total: number): number {
  const n = Number(state.edges);
  return Number.isInteger(n) ? Math.min(Math.max(1, n), Math.max(1, Math.ceil(total / PAGE_ROWS))) : 1;
}

function evidenceText(edge: Edge): string {
  const ev = (edge.evidence[0] ?? {}) as Record<string, unknown>;
  if (typeof ev.excerpt === "string") return ev.excerpt;
  if (edge.origin === "manual") return String(ev.reason ?? "");
  return [ev.field, ev.value].filter(Boolean).join(": ");
}

/** The pages and documents that support the item, with the evidence for each step. */
export function SupportingDocuments({ projectId, state, trace }: { projectId: string; state: ExplorerState; trace: Trace }) {
  return (
    <section aria-labelledby="supporting" data-testid="supporting-documents">
      <h3 id="supporting">Supporting documents</h3>
      {trace.paths.length === 0 ? (
        <p className="empty">No page or document is linked to this item within {trace.depth} steps.</p>
      ) : (
        <ul className="plain">
          {trace.paths.map((p) => (
            <li key={p.key} data-testid="supporting-document">
              <Link href={explorerHref(projectId, state, { node: p.key, item: encodeItem(p.item), seq: undefined, edges: undefined })}>
                {p.label}
              </Link>{" "}
              <span className={`chip ${HEALTH_CHIP[p.freshness] ?? "DEGRADED"}`}>{p.freshness}</span>
              <ol className="hops">
                {p.hops.map((h) => (
                  <li key={h.to} className="hint">
                    {h.edge.kind} ({h.edge.origin}
                    {h.freshness ? `, ${h.freshness}` : ""}): {evidenceText(h.edge)}
                  </li>
                ))}
              </ol>
            </li>
          ))}
        </ul>
      )}
      {(trace.total > trace.paths.length || trace.truncated) && (
        <p className="hint">
          Showing {trace.paths.length} of {trace.truncated ? "at least " : ""}
          {trace.total}.
        </p>
      )}
    </section>
  );
}
