import Link from "next/link";

import { bulkChange, copyNode, moveNode, restoreNodes } from "@/app/breakdown-actions";
import { Choice, Conflict, Field, Form } from "@/components/requirements/Forms";
import { KIND_LABEL, pathText, type BreakdownNode, type Row } from "@/lib/breakdown";

/** Moving, copying, restoring, bulk changes and search on the Breakdown page (INPROOM-348 / story
 * INPROOM-97). The API decides everything; nothing here writes to Jira. */

type Ids = Record<string, string>;
type Item = BreakdownNode | Row;

const label = (r: Row) => (r.path?.length ? `${pathText(r)} › ${r.title}` : r.title);

/** Move to another valid parent, or one place up or down among its siblings; copy as a new draft. */
export function MoveItem({
  node,
  parents,
  siblings,
  ids,
  here,
  disabled,
}: {
  node: Item;
  /** The valid parents for its kind: Epics for a Story, Stories for a Subtask; none for an Epic. */
  parents: Row[];
  siblings: Item[];
  ids: Ids;
  here: string;
  disabled: boolean;
}) {
  const at = siblings.findIndex((s) => s.id === node.id);
  const up = at > 0 ? siblings[at - 1].id : null;
  const down = at >= 0 && at < siblings.length - 1 ? (siblings[at + 2]?.id ?? "") : null;
  const hidden = { ...ids, node_id: node.id, version: node.version, parent_id: node.parent_id ?? "" };
  const options = parents.map((p): [string, string] => [p.id, label(p)]);
  return (
    <section aria-labelledby="move" data-testid="move">
      <h3 id="move">Move or copy</h3>
      <div className="row">
        {up !== null && <Form action={moveNode} testId="move-up" submitLabel="Move up" hidden={{ ...hidden, before: up }} disabled={disabled} className="inline" />}
        {down !== null && <Form action={moveNode} testId="move-down" submitLabel="Move down" hidden={{ ...hidden, before: down }} disabled={disabled} className="inline" />}
      </div>
      {node.kind !== "epic" && options.length > 0 && (
        <Form action={moveNode} testId="move-to" submitLabel={`Move this ${KIND_LABEL[node.kind]}`} hidden={{ ...ids, node_id: node.id, version: node.version }} disabled={disabled}>
          <Conflict reload={`${here}?node=${node.id}`} />
          <Choice name="parent_id" label={`New ${node.kind === "story" ? "Epic" : "Story"}`} options={options} fallback={node.parent_id ?? ""} />
          <p className="hint">Everything below it moves too, and it goes last there. A published item gets its new parent in Jira only after an approved publish.</p>
        </Form>
      )}
      <Form action={copyNode} testId="copy" submitLabel={`Copy this ${KIND_LABEL[node.kind]}`} hidden={{ ...ids, node_id: node.id, ...(node.kind === "epic" ? { parent_id: "" } : {}) }} disabled={disabled}>
        {node.kind !== "epic" && <Choice name="parent_id" label="Copy under" options={options} fallback={node.parent_id ?? ""} />}
        {node.kind !== "subtask" && (
          <label className="check">
            <input type="checkbox" name="children" /> With everything below it
          </label>
        )}
        <p className="hint">The copy is a new draft of your own: it is never linked to this item&apos;s Jira issue.</p>
      </Form>
    </section>
  );
}

/** Items taken out of the tree, newest first, to bring back with what was removed together with them. */
export function RemovedList({ rows, ids, disabled, here, next, later }: { rows: Row[]; ids: Ids; disabled: boolean; here: string; next?: string | null; later?: boolean }) {
  // stays on the page when the list empties, so the outcome of the last restore is still announced
  return (
    <section className="card" aria-labelledby="removed-items" data-testid="removed-list">
      <h2 id="removed-items">Removed items</h2>
      <Form action={restoreNodes} testId="restore" submitLabel="Restore the selected" hidden={ids} disabled={disabled || !rows.length}>
        {!rows.length && !later && <p className="hint" data-testid="nothing-removed">Nothing has been removed.</p>}
        <p className="hint">Each comes back with everything removed together with it, last among its siblings. Published ones come back as new drafts.</p>
        <ul className="plain">
          {rows.map((r) => (
            <li key={r.id} data-testid="removed-item">
              <label className="check">
                <input type="checkbox" name="restore" value={`${r.id}:${r.version}`} /> <span className="chip">{KIND_LABEL[r.kind]}</span> {label(r)}
                <span className="hint">
                  {" "}
                  removed {r.removed_at ? new Date(r.removed_at).toLocaleString("en-GB", { timeZone: "UTC" }) : ""} UTC
                  {r.removed_reason ? `: ${r.removed_reason}` : ""}
                </span>
              </label>
            </li>
          ))}
        </ul>
      </Form>
      {(next || later) && (
        <p className="row" data-testid="removed-pages">
          {later && <Link href={here}>First removed items</Link>}{" "}
          {next && <Link href={`${here}?removed_after=${encodeURIComponent(next)}`}>Next removed items</Link>}
        </p>
      )}
    </section>
  );
}

/** The bulk bar: the checkboxes next to the tree's items belong to this form. */
export function BulkBar({ targets, ids, disabled }: { targets: Row[]; ids: Ids; disabled: boolean }) {
  const options: [string, string][] = targets.map((t) => [t.id, `${KIND_LABEL[t.kind]}: ${label(t)}`]);
  return (
    <section className="card" aria-labelledby="bulk-title" data-testid="bulk">
      <h2 id="bulk-title">Change several</h2>
      <Form action={bulkChange} testId="bulk-change" submitLabel="Apply to the selected" hidden={ids} disabled={disabled} id="bulk">
        <p className="hint">Select items with the boxes in the tree. Everything happens together, or nothing does.</p>
        <Choice name="bulk_op" label="Change" options={[["move", "Move them to"], ["remove", "Remove them, with everything below"]]} fallback="move" />
        <Choice name="parent_id" label="New parent (for a move)" options={options} fallback={options[0]?.[0] ?? ""} />
        <Field name="reason" label="Reason (for a removal, optional)" maxLength={2000} />
      </Form>
    </section>
  );
}

/** Search results across the whole tree, each with its path. */
export function SearchResults({ q, rows, here, next, later }: { q: string; rows: Row[]; here: string; next?: string | null; later?: boolean }) {
  const search = `${here}?q=${encodeURIComponent(q)}`;
  return (
    <section aria-labelledby="results" data-testid="search-results">
      <h3 id="results">
        {rows.length ? `${later ? "More results" : "Found"}: ${rows.length}${next ? "+" : ""}` : later ? "No more results" : "Nothing found"} for “{q}”
      </h3>
      <ul className="links">
        {rows.map((r) => (
          <li key={r.id} data-testid="search-hit">
            <Link href={`${here}?node=${r.id}`}>
              <span className="chip">{KIND_LABEL[r.kind]}</span> {r.title}
            </Link>
            {r.path?.length ? <span className="hint"> in {pathText(r)}</span> : null}
            {r.published_key && <span className="chip info"> {r.published_key}</span>}
          </li>
        ))}
      </ul>
      <p className="row">
        {later && <Link href={search}>First results</Link>}{" "}
        {next && <Link href={`${search}&q_after=${encodeURIComponent(next)}`}>Next results</Link>}{" "}
        <Link href={here}>Clear the search</Link>
      </p>
    </section>
  );
}
