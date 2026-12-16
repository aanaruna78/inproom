"use client";

import { useState } from "react";

/** INPROOM-333: the approved items in tree order, each with an include box inside the Publish form. Leaving
 * a parent out leaves its children out too (unchecked and disabled); an item already in Jira stays in. The
 * form posts the included refs as `include`. */

export type Row = {
  ref: string;
  parent_ref: string | null;
  kind: string;
  action: string;
  title: string;
  parent: string;
  done: boolean;
  skipped: boolean;
  state: string;
  stateLabel: string;
  jira_key: string | null;
  link: string | null;
  code: string | null;
  why: string | null;
};

const KIND: Record<string, string> = { epic: "Epic", story: "Story", subtask: "Subtask" };

export function PublishItems({ rows, editable }: { rows: Row[]; editable: boolean }) {
  const [out, setOut] = useState<Set<string>>(() => new Set(rows.filter((r) => r.skipped && !r.done).map((r) => r.ref)));
  const parentOf = new Map(rows.map((r) => [r.ref, r.parent_ref]));
  const underOut = (ref: string) => {
    for (let p = parentOf.get(ref); p; p = parentOf.get(p)) if (out.has(p)) return p;
    return null;
  };
  const toggle = (ref: string, on: boolean) =>
    setOut((prev) => {
      const next = new Set(prev);
      if (on) next.delete(ref);
      else next.add(ref);
      return next;
    });
  return (
    <table data-testid="publish-items">
      <caption className="visually-hidden">The approved items, parents first, and what happened to each</caption>
      <thead>
        <tr>
          <th scope="col">Include</th>
          <th scope="col">Item</th>
          <th scope="col">Action</th>
          <th scope="col">Parent</th>
          <th scope="col">State</th>
          <th scope="col">Jira</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r) => {
          const blockedBy = underOut(r.ref);
          const included = r.done || (!out.has(r.ref) && !blockedBy);
          const label = `Include ${KIND[r.kind] ?? r.kind} ${r.title}`;
          return (
            <tr key={r.ref} data-testid="publish-item" data-ref={r.ref} data-state={r.state} data-action={r.action}>
              <td>
                <input
                  type="checkbox"
                  name="include"
                  value={r.ref}
                  aria-label={label}
                  checked={included}
                  disabled={!editable || r.done || !!blockedBy}
                  onChange={(e) => toggle(r.ref, e.target.checked)}
                />
                {blockedBy && <span className="hint"> left out with its parent</span>}
              </td>
              <td>
                {KIND[r.kind] ?? r.kind} {r.ref}: {r.title}
              </td>
              <td>{r.action}</td>
              <td>{r.parent}</td>
              <td>
                <span className="chip" data-testid="item-state">
                  {r.stateLabel}
                </span>
                {r.why && (
                  <div className="hint" data-testid="item-why" data-code={r.code ?? ""}>
                    {r.why}
                  </div>
                )}
              </td>
              <td>
                {r.jira_key && r.link ? (
                  <a href={r.link} data-testid="item-key" target="_blank" rel="noreferrer">
                    {r.jira_key}
                  </a>
                ) : (
                  (r.jira_key ?? "")
                )}
              </td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}
