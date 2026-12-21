"use client";

import { useRouter } from "next/navigation";
import { createContext, useActionState, useContext, useEffect, useRef, useState, type ReactNode } from "react";

import { initialFormState, type FormState } from "@/lib/form-state";
import { fieldLabel } from "@/lib/breakdown";
import { ACCEPT, MAX_FILES, MAX_TEXT, nextStep, type FileResult } from "@/lib/requirements";

type Action = (prev: FormState, form: FormData) => Promise<FormState>;

/** The enclosing form's last outcome, so fields inside it (rendered by server pages) keep the user's input. */
const State = createContext<FormState>(initialFormState);

/** A form posting to a server action: announces the outcome, keeps the input after an error, and sends one
 * Idempotency-Key per form instance. */
export function Form({
  action,
  testId,
  submitLabel,
  hidden,
  children,
  className = "stack",
  disabled,
  danger,
  id,
}: {
  action: Action;
  /** Lets inputs elsewhere on the page belong to this form (`form={id}`), e.g. checkboxes in a tree. */
  id?: string;
  testId: string;
  submitLabel: string;
  hidden?: Record<string, string | number>;
  children?: ReactNode;
  className?: string;
  disabled?: boolean;
  danger?: boolean;
}) {
  const [state, formAction, pending] = useActionState(action, initialFormState);
  const [key, setKey] = useState(() => crypto.randomUUID());
  const summary = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (state.status === "error") summary.current?.focus();
    if (state.status === "success") setKey(crypto.randomUUID());
  }, [state]);
  return (
    <form action={formAction} className={className} data-testid={testId} id={id}>
      {state.status !== "idle" && (
        <div
          ref={summary}
          tabIndex={-1}
          role={state.status === "error" ? "alert" : "status"}
          className={`alert ${state.status}`}
          data-testid={`${testId}-${state.status}`}
        >
          {state.message}
          {state.traceId && <div className="hint">Reference: {state.traceId}</div>}
        </div>
      )}
      <input type="hidden" name="idempotency_key" value={key} />
      {Object.entries(hidden ?? {}).map(([k, v]) => (
        <input key={k} type="hidden" name={k} value={String(v)} />
      ))}
      <State.Provider value={state}>{children}</State.Provider>
      <button type="submit" className={danger ? "danger" : "primary"} disabled={pending || disabled}>
        {pending ? "Working…" : submitLabel}
      </button>
    </form>
  );
}

/** The draft's text with a live character count. */
export function DraftText({ fallback = "" }: { fallback?: string }) {
  const state = useContext(State);
  const defaultValue = state.values?.text ?? fallback;
  const error = state.code === "PRECONDITION_FAILED";
  const [count, setCount] = useState(defaultValue.length);
  return (
    <label>
      Requirements, in your own words
      <textarea
        name="text"
        rows={10}
        maxLength={MAX_TEXT}
        defaultValue={defaultValue}
        aria-describedby="draft-text-count"
        aria-invalid={error || undefined}
        onChange={(e) => setCount(e.target.value.length)}
        data-testid="draft-text"
      />
      <span className="hint" id="draft-text-count" aria-live="polite">
        {count.toLocaleString("en-GB")} of {MAX_TEXT.toLocaleString("en-GB")} characters. Separate topics with a blank line.
      </span>
    </label>
  );
}

/** Upload (or replace) through the route handler, which streams the files to the API with the user's
 * token; each file gets its own result. */
export function Upload({
  url,
  replace,
  label,
  testId,
}: {
  url: string;
  replace?: { documentId: string; seq: number; filename: string };
  label: string;
  testId: string;
}) {
  const router = useRouter();
  const [pending, setPending] = useState(false);
  const [results, setResults] = useState<FileResult[] | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [over, setOver] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const status = useRef<HTMLDivElement>(null);

  async function send(files: FileList | File[]) {
    if (!files.length) return;
    setPending(true);
    setProblem(null);
    setResults(null);
    const form = new FormData();
    for (const f of Array.from(files)) form.append(replace ? "file" : "files", f, f.name);
    if (replace) {
      form.append("document_id", replace.documentId);
      form.append("seq", String(replace.seq));
    }
    try {
      const r = await fetch(url, { method: "POST", body: form });
      const body = await r.json().catch(() => ({}));
      if (!r.ok) setProblem(`${body.detail ?? body.title ?? "The upload failed."} ${body.code ? nextStep(body.code) : ""}`.trim());
      else setResults(body.files ?? null);
      router.refresh();
    } catch {
      setProblem("The upload did not reach the server. Check your connection and try again.");
    } finally {
      setPending(false);
      if (input.current) input.current.value = "";
      status.current?.focus();
    }
  }

  return (
    <div className={`dropzone ${over ? "over" : ""}`} data-testid={testId}
      onDragOver={(e) => { e.preventDefault(); setOver(true); }}
      onDragLeave={() => setOver(false)}
      onDrop={(e) => { e.preventDefault(); setOver(false); void send(e.dataTransfer.files); }}>
      <label>
        {label}
        <input
          ref={input}
          type="file"
          name={replace ? "file" : "files"}
          multiple={!replace}
          accept={ACCEPT}
          disabled={pending}
          onChange={(e) => e.target.files && void send(e.target.files)}
          data-testid={`${testId}-input`}
        />
        <span className="hint">
          {replace ? `Replaces ${replace.filename}.` : `PDF, DOCX, Markdown, HTML or text; up to ${MAX_FILES} files at a time. Drop them here or choose them.`}
        </span>
      </label>
      <div ref={status} tabIndex={-1} aria-live="polite" data-testid={`${testId}-status`}>
        {pending && <p role="status">Uploading and scanning…</p>}
        {problem && <p role="alert" className="alert error">{problem}</p>}
        {results && (
          <ul className="results" data-testid={`${testId}-results`}>
            {results.map((f, i) => (
              <li key={`${f.filename}-${i}`} data-outcome={f.outcome}>
                <strong>{f.filename}</strong>:{" "}
                {f.outcome === "added"
                  ? `added${f.scan === "clean" ? ", scanned clean" : ""}.`
                  : f.outcome === "duplicate"
                    ? "already in this draft."
                    : `${String(f.error?.detail ?? "rejected")}. ${nextStep(String(f.error?.code ?? ""))}`}
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}

/** Refreshes the page while an analysis is queued, waiting or running. */
export function Poll({ active, every = 2000 }: { active: boolean; every?: number }) {
  const router = useRouter();
  useEffect(() => {
    if (!active) return;
    const id = setInterval(() => router.refresh(), every);
    return () => clearInterval(id);
  }, [active, every, router]);
  return null;
}

/** A text input (or textarea when `rows` is given) that shows the submitted value again after an error. */
export function Field({
  name,
  label,
  fallback,
  rows,
  required,
  maxLength,
}: {
  name: string;
  label: string;
  fallback?: string;
  rows?: number;
  required?: boolean;
  maxLength?: number;
}) {
  const state = useContext(State);
  const props = {
    name,
    required,
    maxLength,
    defaultValue: state.values?.[name] ?? fallback,
    "aria-invalid": state.field === name || undefined,
  };
  return (
    <label>
      {label}
      {rows ? <textarea rows={rows} {...props} /> : <input {...props} />}
    </label>
  );
}

/** A select that shows the submitted choice again after an error. */
export function Choice({
  name,
  label,
  options,
  fallback,
}: {
  name: string;
  label: string;
  options: [string, string][];
  fallback: string;
}) {
  const state = useContext(State);
  return (
    <label>
      {label}
      <select name={name} defaultValue={state.values?.[name] ?? fallback}>
        {options.map(([value, text]) => (
          <option key={value} value={value}>
            {text}
          </option>
        ))}
      </select>
    </label>
  );
}

/** What someone else changed while this form was open (INPROOM-348), from a refused save: the person applies
 * their own change on top of the newer version, or keeps the other change by reloading. */
export function Conflict({ reload }: { reload: string }) {
  const state = useContext(State);
  const label = (f: string) =>
    ({ title: "Title", parent_id: "Parent", position: "Place among its siblings" })[f] ?? fieldLabel(f.replace(/^fields\./, ""));
  const c = state.conflict;
  if (!c) return null;
  const shown = (v: unknown) =>
    v === null || v === undefined || v === "" ? "empty" : typeof v === "string" ? v : Array.isArray(v) ? v.map((i) => (i as { text?: string }).text ?? JSON.stringify(i)).join("; ") : JSON.stringify(v);
  return (
    <section className="alert warning" aria-labelledby="conflict-title" data-testid="conflict">
      <h4 id="conflict-title">Changed meanwhile{c.by.length > 1 ? ` by ${c.by.length} people` : ""}</h4>
      {c.changed === null ? (
        <p>The version you had is too old to compare: reload to see the current item.</p>
      ) : (
        <table data-testid="conflict-changes">
          <caption className="visually-hidden">What changed since you opened it</caption>
          <thead>
            <tr>
              <th scope="col">Field</th>
              <th scope="col">Was</th>
              <th scope="col">Now</th>
            </tr>
          </thead>
          <tbody>
            {c.changed.map((x) => (
              <tr key={x.field} data-field={x.field}>
                <th scope="row">{label(x.field)}</th>
                <td>{x.was === null && x.now === null ? "not shown to you" : shown(x.was)}</td>
                <td>{x.was === null && x.now === null ? "not shown to you" : shown(x.now)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <div className="row">
        <button type="submit" name="on_top" value={String(c.version)} className="primary" data-testid="apply-on-top">
          Apply mine on top
        </button>
        <a href={reload} data-testid="keep-theirs">
          Keep theirs (discard mine)
        </a>
      </div>
    </section>
  );
}
