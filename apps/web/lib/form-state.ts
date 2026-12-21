export type FormState = {
  status: "idle" | "error" | "success";
  message?: string;
  code?: string;
  /** Field the error relates to, so the input can be marked aria-invalid. */
  field?: string;
  /** Submitted values, echoed back so the form keeps the user's input after an error. */
  values?: Record<string, string>;
  traceId?: string;
  /** A save refused because someone changed the item meanwhile (INPROOM-347): what they changed, and the
   * version to apply this change on top of. */
  conflict?: { changed: { field: string; was: unknown; now: unknown }[] | null; by: string[]; version: number };
};

export const initialFormState: FormState = { status: "idle" };
