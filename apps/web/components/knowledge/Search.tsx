import Link from "next/link";

import type { components } from "@/lib/api-schema";
import { BROWSE_KINDS, encodeItem, explorerHref, formatTime, HEALTH_CHIP, type ExplorerState } from "@/lib/knowledge";

type Result = components["schemas"]["RetrieveResult"];

const REASONS: Record<string, string> = {
  NO_CONTENT: "This project has no searchable content in that scope yet.",
  ALL_FILTERED: "Matching content exists, but your freshness filters exclude all of it.",
  NO_MATCH: "Nothing matched your query.",
  LOW_RELEVANCE: "Some passages came close, but none matched a query term or was similar enough to count as evidence.",
};

/** The search form (a GET form: results are a shareable URL). */
export function SearchForm({ projectId, state }: { projectId: string; state: ExplorerState }) {
  return (
    <form method="get" action={`/projects/${projectId}/knowledge`} role="search" className="search" aria-label="Search knowledge">
      {state.kind && <input type="hidden" name="kind" value={state.kind} />}
      {state.density && <input type="hidden" name="density" value={state.density} />}
      <label className="query">
        Search knowledge
        <input name="q" type="search" defaultValue={state.q ?? ""} maxLength={2000} placeholder='words, "phrases", -exclude' required />
      </label>
      <div className="filters">
        <label>
          Mode
          <select name="mode" defaultValue={state.mode ?? "hybrid"}>
            <option value="hybrid">Hybrid</option>
            <option value="keyword">Keyword</option>
            <option value="semantic">Semantic</option>
          </select>
        </label>
        <label>
          Kind
          <select name="kinds" defaultValue={state.kinds ?? ""}>
            <option value="">All kinds</option>
            {BROWSE_KINDS.map((k) => (
              <option key={k.kind} value={k.kind}>
                {k.label}
              </option>
            ))}
          </select>
        </label>
        <label>
          Change seen by INPROOM in the last
          <select name="days" defaultValue={state.days ?? ""}>
            <option value="">any time</option>
            <option value="1">day</option>
            <option value="7">7 days</option>
            <option value="30">30 days</option>
            <option value="365">year</option>
          </select>
        </label>
        <label className="check">
          <input type="checkbox" name="fresh" value="1" defaultChecked={state.fresh === "1"} /> Exclude stale sources
        </label>
      </div>
      <button type="submit" className="primary">
        Search
      </button>
    </form>
  );
}

/** Cited, explained results; an explicit verdict when the project holds no supporting evidence. */
export function SearchResults({ projectId, state, result }: { projectId: string; state: ExplorerState; result: Result }) {
  const { evidence, items, degraded, degraded_reason } = result;
  return (
    <div data-testid="search-results">
      <p role="status" aria-live="polite" className="hint" data-testid="result-count">
        {items.length} result{items.length === 1 ? "" : "s"} for “{state.q}” ({result.mode}
        {result.model ? `, ${result.model}` : ""})
        {result.ignored_terms.length > 0 && ` · ignored: ${result.ignored_terms.join(", ")}`}
      </p>
      {degraded.includes("semantic") && (
        <p className="alert warning" role="status" data-testid="search-degraded">
          {degraded_reason === "policy"
            ? "Semantic search is off for this project: its model policy does not allow the configured embedder."
            : degraded_reason === "key"
              ? "Semantic search is off for this project: it uses its own model keys, and none is granted for the embedding model."
              : "Semantic search is unavailable right now;"}{" "}
          {degraded_reason === "policy" || degraded_reason === "key" ? "These results come from" : "these results come from"}{" "}
          keyword matching only.
        </p>
      )}
      {evidence.status === "insufficient" && (
        <div className="alert warning" role="status" data-testid="insufficient-evidence">
          <strong>Not enough evidence.</strong> {REASONS[evidence.reason ?? ""] ?? evidence.detail}
          <div className="hint">Do not draw conclusions from this project's knowledge for this question.</div>
        </div>
      )}
      <ol className="results">
        {items.map((hit) => {
          const c = hit.citation;
          const ref = encodeItem({ kind: c.kind, source_id: c.source_id, external_id: c.external_id });
          const k = hit.explanation.keyword;
          const s = hit.explanation.semantic;
          const freshness = String((hit.provenance as Record<string, unknown>).freshness ?? "unknown");
          return (
            <li key={`${ref}|${c.seq}|${c.anchor ?? ""}`} className="result" data-testid="search-hit">
              <div className="result-head">
                <Link href={explorerHref(projectId, state, { item: ref, seq: String(c.seq), node: undefined, edges: undefined })} aria-current={state.item === ref ? "true" : undefined}>
                  {hit.title || c.external_id}
                </Link>
                <span className={`chip ${HEALTH_CHIP[freshness] ?? "DEGRADED"}`}>{freshness}</span>
              </div>
              {hit.path.length > 0 && <div className="hint">{hit.path.join(" › ")}</div>}
              <p className="excerpt">{hit.text.length > 320 ? `${hit.text.slice(0, 319)}…` : hit.text}</p>
              <div className="badges">
                <cite className="citation" data-testid="hit-citation">
                  {c.kind}:{c.external_id}@{c.seq}
                  {c.anchor ? `#${c.anchor}` : ""}
                </cite>
                {k && (
                  <span className="badge" title={`keyword rank ${k.rank}, score ${k.score}`}>
                    keyword #{k.rank}
                    {k.terms.length > 0 ? `: ${k.terms.join(", ")}` : ""}
                  </span>
                )}
                {s && (
                  <span className="badge" title={`semantic rank ${s.rank}`}>
                    semantic #{s.rank} ({s.similarity.toFixed(2)})
                  </span>
                )}
                {!hit.explanation.supported && <span className="badge weak">not evidence</span>}
                {hit.also_in.length > 0 && <span className="badge">also in {hit.also_in.length} more</span>}
                <span className="hint">retrieved {formatTime(hit.retrieved_at)}</span>
              </div>
            </li>
          );
        })}
      </ol>
    </div>
  );
}
