import "server-only";

import { asProblem, type Problem } from "./api";

/** Data or a problem, never neither: a failed read cannot be mistaken for an empty one (INPROOM-233). */
export type Read<T> = { data: T; problem?: undefined } | { data?: undefined; problem: Problem };

export async function read<T>(call: Promise<{ data?: T; error?: unknown; response: Response }>): Promise<Read<T>> {
  let result;
  try {
    result = await call;
  } catch {
    return { problem: { status: 503, code: "API_UNREACHABLE", title: "The INPROOM API did not answer", detail: "Try again in a moment." } };
  }
  const { data, error, response } = result;
  if (response.ok && data !== undefined) return { data };
  const problem = asProblem(error, response.status);
  return { problem: { ...problem, trace_id: problem.trace_id ?? response.headers.get("X-Trace-Id") ?? undefined } };
}
