import AxeBuilder from "@axe-core/playwright";
import { spawn, type ChildProcess } from "node:child_process";
import { expect, test, type APIRequestContext, type Browser, type Page } from "@playwright/test";

/**
 * INPROOM-342 / story INPROOM-50: following requirements to Jira and settling what people changed there, against
 * the real API, worker and database; Jira is the fake on :18091 (project LEG), the model the fake on :18093.
 * 1) A breakdown generated from an approved baseline is published. The trace goes from a requirement, with the
 *    passage it was written from, to its Story and Jira issue, and back from the Jira key.
 * 2) A person edits two titles in Jira. "Check now" shows both values; nothing changed on either side.
 *    "Take Jira's value" changes the breakdown; "Keep ours" goes out with the next approved review.
 * 3) A person deletes an issue in Jira: it shows as missing, "Unlink" drops it and it reads as not in Jira.
 * 4) A viewer reads the same trace with no controls.
 * 5) INPROOM-344: the Epic is not removed while its issues are in Jira. Once Jira no longer has one Story, that
 *    Story is removed from the Breakdown page, and its requirement is a gap again.
 * Axe at each state; screenshots.
 */

const SHOTS = process.env.E2E_SCREENSHOT_DIR;
const API = "http://localhost:8000";
const FAKE_JIRA = "http://localhost:18091";
const MODEL = "http://localhost:18093";
const TOKEN_URL = "http://localhost:18080/realms/inproom/protocol/openid-connect/token";
const EMAIL = "bot@acme.example";
const VALID_TOKEN = "ATATT3xFfGF0VALID00000000000000000000000000000000000000000000000000000000=AB12CD34";
type H = Record<string, string>;

async function shot(page: Page, name: string) {
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true });
}

async function auth(request: APIRequestContext, username: string): Promise<H> {
  const r = await request.post(TOKEN_URL, {
    form: { grant_type: "password", client_id: "inproom-dev-cli", username, password: `${username}-local` },
  });
  return { Authorization: `Bearer ${(await r.json()).access_token}` };
}

async function signedInPage(browser: Browser, path: string, username: string) {
  const page = await (await browser.newContext()).newPage();
  await page.goto(path);
  await page.locator("#username").fill(username);
  await page.locator("#password").fill(`${username}-local`);
  await page.locator("#kc-login").click();
  await expect(page.getByTestId("signed-in-user")).toBeVisible();
  return page;
}

async function accessible(page: Page, state: string) {
  const { violations } = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]).analyze();
  const bad = violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(" | ")}`), state).toEqual([]);
}

async function poll<T>(get: () => Promise<T>, done: (v: T) => boolean, timeout = 60_000): Promise<T> {
  const end = Date.now() + timeout;
  for (;;) {
    const v = await get();
    if (done(v)) return v;
    if (Date.now() > end) throw new Error(`timed out: ${JSON.stringify(v).slice(0, 500)}`);
    await new Promise((r) => setTimeout(r, 500));
  }
}

const run = Date.now().toString(36).slice(-5);
let worker: ChildProcess | undefined;
test.afterAll(() => {
  try {
    if (worker?.pid) process.kill(-worker.pid, "SIGTERM");
  } catch {
    /* already gone */
  }
});

function startWorker(tenantId: string) {
  const models = [
    {
      name: "fake",
      adapter: "openai-compatible",
      model: "fake-breakdown",
      location: "local",
      base_url: `${MODEL}/v1`,
      api_key_env: "INPROOM_MODEL_KEY_MAIN",
      context_tokens: 100000,
      max_output_tokens: 8000,
    },
  ];
  worker = spawn("uv", ["run", "python", "-m", "app.worker", "--poll", "1", "--tick", "1", "--tenant", tenantId], {
    cwd: "../api",
    detached: true,
    env: {
      ...process.env,
      INPROOM_MODELS: JSON.stringify(models),
      INPROOM_MODEL_KEY_MAIN: "sk-canary-" + "k".repeat(30),
      INPROOM_MODEL_ALLOWED_HOSTS: MODEL,
      INPROOM_MODEL_LOCAL_ALLOWED_HOSTS: MODEL,
      INPROOM_SYNC_INTERVAL_SECONDS: "600",
      INPROOM_HEALTH_INTERVAL_SECONDS: "600",
      INPROOM_JIRA_ALLOWED_HOSTS: `*.atlassian.net,${FAKE_JIRA}`,
    },
    stdio: "ignore",
  });
}

async function json(call: Promise<import("@playwright/test").APIResponse>, status: number) {
  const r = await call;
  expect(r.status(), await r.text()).toBe(status);
  return r.status() === 204 ? null : r.json();
}

const once = () => ({ "Idempotency-Key": crypto.randomUUID() });

async function member(request: APIRequestContext, alice: H, projectId: string, username: string, role: string) {
  const me = await json(request.get(`${API}/v1/me`, { headers: await auth(request, username) }), 200);
  await json(request.put(`${API}/v1/projects/${projectId}/members/${me.user_id}`, { headers: alice, data: { roles: [role] } }), 200);
}

async function settings(request: APIRequestContext, h: H, projectId: string, values: Record<string, unknown>) {
  const url = `${API}/v1/projects/${projectId}/settings`;
  const current = await json(request.get(url, { headers: h }), 200);
  await json(request.put(url, { headers: { ...h, "If-Match": `"${current.version}"` }, data: { settings: values } }), 200);
}

async function approvedBaseline(request: APIRequestContext, h: H, projectId: string): Promise<string> {
  const reqs = `${API}/v1/projects/${projectId}/requirements`;
  const text = "Users sign in with the company SSO.\n\nAfter 30 minutes without activity the session ends.";
  const draft = await json(request.post(reqs, { headers: { ...h, ...once() }, data: { title: "Sign-in", text } }), 201);
  const analyses = `${reqs}/${draft.id}/analyses`;
  const queued = await json(request.post(analyses, { headers: { ...h, ...once() }, data: { revision: draft.revision } }), 202);
  const a = await poll(
    async () => (await request.get(`${analyses}/${queued.id}`, { headers: h })).json(),
    (x) => x.status === "succeeded" || x.status === "failed",
  );
  expect(a.status).toBe("succeeded");
  for (const item of a.requirements)
    await json(request.patch(`${analyses}/${a.id}/items/${item.id}`, { headers: { ...h, "If-Match": `"${item.version}"` }, data: { review: "confirmed" } }), 200);
  const d = await json(request.get(`${reqs}/${draft.id}`, { headers: h }), 200);
  return (await json(request.post(`${reqs}/${draft.id}/approve`, { headers: { ...h, "If-Match": `"${d.version}"` } }), 201)).id;
}

/** Dave submits, erin accepts and publishes, through the API: those pages have their own specs. */
async function publish(request: APIRequestContext, projectId: string) {
  const base = `${API}/v1/projects/${projectId}/breakdown`;
  const erin = await auth(request, "erin");
  const review = await json(request.post(`${base}/reviews`, { headers: { ...(await auth(request, "dave")), ...once() } }), 201);
  const { submission, proposal_version, proposal_sha256 } = review;
  const decision = { decision: "accept", submission, proposal_version, proposal_sha256 };
  await json(request.post(`${base}/reviews/${review.id}/decision`, { headers: { ...erin, ...once() }, data: decision }), 200);
  const started = await json(
    request.post(`${base}/publish`, { headers: { ...erin, ...once() }, data: { review_id: review.id, submission, proposal_sha256, skip: [] } }),
    202,
  );
  const done = await poll(
    async () => (await request.get(`${base}/publish/${started.id}`, { headers: erin })).json(),
    (r) => !["running", "waiting"].includes(r.status),
  );
  expect(done.status, JSON.stringify(done).slice(0, 800)).toBe("finished");
  await poll(
    async () => (await request.get(`${base}/trace`, { headers: erin })).json(),
    (t) => !t.checking && !!t.checked_at,
  );
  return review;
}

const inJira = async (request: APIRequestContext) =>
  (await (await request.get(`${FAKE_JIRA}/_fake/writes`)).json()) as { method: string; key: string }[];

async function checkNow(page: Page) {
  await page.getByTestId("check").getByRole("button", { name: "Check now" }).click();
  await expect(page.getByTestId("checked")).toHaveAttribute("data-checking", "false", { timeout: 60_000 });
}

test("trace a requirement to Jira and back; take, keep and publish; a deleted issue; a viewer", async ({ browser, request }) => {
  test.setTimeout(420_000);
  expect((await request.post(`${FAKE_JIRA}/_fake/reset`)).status()).toBe(204);
  const alice = await auth(request, "alice");
  startWorker((await json(request.get(`${API}/v1/me`, { headers: alice }), 200)).tenant_id);
  const w = await json(request.post(`${API}/v1/workspaces`, { headers: alice, data: { slug: `tr-${run}`, name: `Trace ${run}` } }), 201);
  const key = `T${run.toUpperCase().replace(/[^A-Z0-9]/g, "")}`.slice(0, 10);
  const p = await json(request.post(`${API}/v1/workspaces/${w.id}/projects`, { headers: alice, data: { key, name: `Trace ${run}`, mode: "NEW" } }), 201);
  const base = `${API}/v1/projects/${p.id}/breakdown`;
  const connection = await json(
    request.post(`${API}/v1/connections`, {
      headers: alice,
      data: { provider: "jira", display_name: `Jira trace ${run}`, base_url: FAKE_JIRA, email: EMAIL, token: VALID_TOKEN },
    }),
    201,
  );
  await json(request.put(`${API}/v1/projects/${p.id}/sources/jira/${connection.id}:LEG`, { headers: alice }), 200);
  await member(request, alice, p.id, "dave", "developer");
  await member(request, alice, p.id, "erin", "product_owner");
  await settings(request, alice, p.id, { write_mode: "approved_writes", approvals: { required_scopes: ["plan", "requirement"] } });

  // 1) Generated from an approved baseline, accepted, approved and published.
  const baseline = await approvedBaseline(request, alice, p.id);
  const g = await json(request.post(`${base}/runs`, { headers: { ...alice, ...once() }, data: { action: "generate", baseline_id: baseline } }), 202);
  await poll(
    async () => (await request.get(`${base}/runs/${g.id}`, { headers: alice })).json(),
    (r) => r.status === "succeeded",
  );
  const proposed = (await json(request.get(base, { headers: alice }), 200)).suggestions[0];
  await json(request.post(`${base}/suggestions/${proposed.id}/decision`, { headers: { ...alice, "If-Match": `"${proposed.version}"` }, data: { action: "accept" } }), 200);
  await publish(request, p.id);
  const stories = (await json(request.get(base, { headers: alice }), 200)).nodes.filter((n: { kind: string }) => n.kind === "story");
  expect(stories).toHaveLength(2);
  const [first, second] = stories as { id: string; title: string; published_key: string }[];

  const dave = await signedInPage(browser, `/projects/${p.id}/breakdown`, "dave");
  await dave.getByTestId("trace-link").getByRole("link", { name: "Traceability" }).click();
  await expect(dave.getByRole("heading", { level: 1 })).toHaveText("Traceability");
  const one = dave.locator('[data-testid="trace-requirement"][data-n="1"]');
  await expect(one.getByTestId("citations")).toContainText("Users sign in with the company SSO.");
  await expect(one.locator('[data-kind="story"]').getByTestId("link-state")).toHaveAttribute("data-state", "in_sync");
  await expect(dave.getByTestId("gap-no_node")).toContainText("none");
  await accessible(dave, "in sync");
  await shot(dave, "trace-1-in-sync");
  await dave.getByTestId("find").getByLabel("Jira key").fill(first.published_key);
  await dave.getByTestId("find").getByRole("button", { name: "Find" }).click();
  await expect(dave.getByTestId("trace-requirement")).toHaveCount(1);
  await expect(dave.getByTestId("trace-requirement")).toContainText(first.title);
  await dave.getByRole("link", { name: "Show everything" }).click();

  // 2) Two titles edited in Jira: shown side by side, then one taken and one kept.
  const writes = (await inJira(request)).length;
  for (const [s, summary] of [
    [first, "Sign in with Google too"],
    [second, "Log people out sooner"],
  ] as const)
    await request.post(`${FAKE_JIRA}/_fake/edit-issue`, { data: { key: s.published_key, summary } });
  await checkNow(dave);
  await expect(dave.getByTestId("link-change")).toHaveCount(2);
  const changeOf = (title: string) => dave.getByTestId("link-change").filter({ hasText: title });
  await expect(changeOf(first.title).getByTestId("ours")).toHaveText(first.title);
  await expect(changeOf(first.title).getByTestId("theirs")).toHaveText("Sign in with Google too");
  await accessible(dave, "changed in Jira");
  await shot(dave, "trace-2-changed");
  await dave.goto(`/projects/${p.id}/breakdown`);
  await expect(dave.getByTestId("link-marker")).toHaveCount(2);
  await accessible(dave, "breakdown marks");
  await shot(dave, "trace-3-breakdown-marks");
  await dave.goto(`/projects/${p.id}/breakdown/trace`);
  await changeOf(first.title).getByRole("button", { name: "Take Jira's value" }).click();
  await expect(dave.getByTestId("link-change")).toHaveCount(1);
  await expect(dave.getByTestId("trace-requirements")).toContainText("Sign in with Google too");
  await changeOf(second.title).getByRole("button", { name: "Keep ours" }).click();
  await expect(dave.getByTestId("link-change")).toHaveCount(0);
  expect(await inJira(request), "deciding writes nothing").toHaveLength(writes);
  await publish(request, p.id);
  const sent = (await inJira(request)).slice(writes);
  expect(sent, "only the kept title is sent").toEqual([{ method: "PUT", key: second.published_key }]);

  // 3) An issue deleted in Jira.
  expect((await request.post(`${FAKE_JIRA}/_fake/delete-issue`, { data: { key: second.published_key } })).status()).toBe(204);
  await dave.reload();
  await checkNow(dave);
  const gone = dave.getByTestId("link-change");
  await expect(gone).toHaveAttribute("data-state", "missing");
  await accessible(dave, "missing");
  await shot(dave, "trace-4-missing");

  // 4) A viewer sees the same, with no controls.
  await member(request, alice, p.id, "erin", "viewer");
  const erin = await signedInPage(browser, `/projects/${p.id}/breakdown/trace`, "erin");
  await expect(erin.getByTestId("link-change")).toHaveAttribute("data-state", "missing");
  await expect(erin.getByTestId("decide-why")).toBeVisible();
  for (const control of ["check", "unlink"]) await expect(erin.getByTestId(control)).toHaveCount(0);
  await accessible(erin, "viewer");
  await shot(erin, "trace-5-viewer");

  await gone.getByTestId("unlink").getByLabel("Reason (optional)").fill("Deleted by mistake");
  await gone.getByTestId("unlink").getByRole("button", { name: "Unlink" }).click();
  await expect(dave.getByTestId("link-change")).toHaveCount(0);
  await expect(dave.getByTestId("gap-not_published")).toContainText("requirement");
  await accessible(dave, "unlinked");
  await shot(dave, "trace-6-unlinked");

  // 5) Removing: refused for the whole Epic, then the Story whose issue is deleted goes.
  const sentBefore = (await inJira(request)).length;
  await dave.goto(`/projects/${p.id}/breakdown`);
  await dave.locator('[data-testid="node"][data-kind="epic"] > [data-testid="node-link"]').click();
  await expect(dave.getByTestId("remove-below").getByRole("listitem")).toHaveCount(2);
  await dave.getByTestId("remove-node").getByRole("button", { name: "Remove 3 items" }).click();
  await expect(dave.getByTestId("remove-node-error")).toContainText("Nothing was removed. If the issue is no longer wanted, delete it in Jira first.");
  await expect(dave.getByTestId("node")).toHaveCount(3);
  await accessible(dave, "removal refused");
  await shot(dave, "remove-1-refused");
  expect((await request.post(`${FAKE_JIRA}/_fake/delete-issue`, { data: { key: first.published_key } })).status()).toBe(204);
  await dave.goto(`/projects/${p.id}/breakdown/trace`);
  await checkNow(dave);
  await expect(dave.getByTestId("link-change")).toHaveAttribute("data-state", "missing");
  await shot(dave, "remove-2-offered");
  await dave.getByTestId("remove-link").getByRole("link", { name: "Remove the item" }).click();
  await expect(dave.getByTestId("remove-published")).toContainText(first.published_key);
  await dave.getByTestId("remove-node").getByLabel("Reason (optional)").fill("Dropped from the release");
  await accessible(dave, "removal form");
  await shot(dave, "remove-3-form");
  await dave.getByTestId("remove-node").getByRole("button", { name: "Remove this Story" }).click();
  await expect(dave.getByTestId("removed")).toContainText("The item was removed.");
  await expect(dave.getByTestId("node")).toHaveCount(2);
  await accessible(dave, "removed");
  await shot(dave, "remove-4-removed");
  expect(await inJira(request), "removing writes nothing").toHaveLength(sentBefore);
  await dave.goto(`/projects/${p.id}/breakdown/trace`);
  await expect(dave.getByTestId("gap-no_node")).toContainText("requirement 1");
});
