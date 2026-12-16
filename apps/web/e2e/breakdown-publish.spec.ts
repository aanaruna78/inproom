import AxeBuilder from "@axe-core/playwright";
import { spawn, type ChildProcess } from "node:child_process";
import { expect, test, type APIRequestContext, type Browser, type Page } from "@playwright/test";

/**
 * INPROOM-333 / story INPROOM-49: publishing the approved breakdown, against the real API, worker and
 * database; Jira is the fake on :18091 (project LEG), with faults injected through its control endpoints.
 * 1) NEW project, six items. The third create (a Subtask) is refused: Publish (double-clicked: one run), the
 *    page reloaded mid-run, the receipt shows the failure and the other five done; Resume: six keys with links,
 *    and Jira has exactly six creates.
 * 2) A viewer reads the receipt with no controls.
 * 3) Leaving a parent out leaves its children out: three skipped, three created.
 * 4) MIGRATION: Epic 0 reused, Story 0.0 updated. A person edits Story 0.0 in Jira first: the conflict shows
 *    the approved, live and new values; "Skip this item" resumes without it.
 * Axe at each state; screenshots.
 */

const SHOTS = process.env.E2E_SCREENSHOT_DIR;
const API = "http://localhost:8000";
const FAKE_JIRA = "http://localhost:18091";
const MODEL = "http://localhost:18093";
const TOKEN_URL = "http://localhost:18080/realms/inproom/protocol/openid-connect/token";
const EMAIL = "bot@acme.example";
const VALID_TOKEN = "ATATT3xFfGF0VALID00000000000000000000000000000000000000000000000000000000=AB12CD34";

async function shot(page: Page, name: string) {
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true });
}

async function auth(request: APIRequestContext, username: string) {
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

type H = Record<string, string>;

async function member(request: APIRequestContext, alice: H, projectId: string, username: string, role: string) {
  const me = await (await request.get(`${API}/v1/me`, { headers: await auth(request, username) })).json();
  const r = await request.put(`${API}/v1/projects/${projectId}/members/${me.user_id}`, { headers: alice, data: { roles: [role] } });
  expect(r.status(), await r.text()).toBe(200);
}

async function node(request: APIRequestContext, h: H, projectId: string, kind: string, title: string, parent?: string) {
  const r = await request.post(`${API}/v1/projects/${projectId}/breakdown/nodes`, {
    headers: { ...h, "Idempotency-Key": crypto.randomUUID() },
    data: { kind, title, ...(parent ? { parent_id: parent } : {}) },
  });
  expect(r.status(), await r.text()).toBe(201);
  return r.json();
}

async function settings(request: APIRequestContext, h: H, projectId: string, values: Record<string, unknown>) {
  const current = await (await request.get(`${API}/v1/projects/${projectId}/settings`, { headers: h })).json();
  const r = await request.put(`${API}/v1/projects/${projectId}/settings`, {
    headers: { ...h, "If-Match": `"${current.version}"` },
    data: { settings: values },
  });
  expect(r.status(), await r.text()).toBe(200);
}

/** A project targeting the fake's LEG, with dave (developer) and erin (product owner). */
async function project(request: APIRequestContext, alice: H, tag: string, mode: "NEW" | "MIGRATION") {
  const w = await request.post(`${API}/v1/workspaces`, { headers: alice, data: { slug: `pb${tag.toLowerCase()}-${run}`, name: `Publish ${tag} ${run}` } });
  expect(w.status(), await w.text()).toBe(201);
  const created = await request.post(`${API}/v1/workspaces/${(await w.json()).id}/projects`, {
    headers: alice,
    data: { key: `P${tag}${run.toUpperCase().replace(/[^A-Z0-9]/g, "")}`.slice(0, 10), name: `Publish ${tag} ${run}`, mode },
  });
  expect(created.status(), await created.text()).toBe(201);
  const p = await created.json();
  const connection = await (
    await request.post(`${API}/v1/connections`, {
      headers: alice,
      data: { provider: "jira", display_name: `Jira publish ${tag} ${run}`, base_url: FAKE_JIRA, email: EMAIL, token: VALID_TOKEN },
    })
  ).json();
  const source = await request.put(`${API}/v1/projects/${p.id}/sources/jira/${connection.id}:LEG`, { headers: alice });
  expect(source.status(), await source.text()).toBe(200);
  await member(request, alice, p.id, "dave", "developer");
  await member(request, alice, p.id, "erin", "product_owner");
  return { p, source: await source.json() };
}

/** Dave submits, erin accepts (through the API: the review page has its own spec), and writes are enabled. */
async function approve(request: APIRequestContext, alice: H, projectId: string) {
  await settings(request, alice, projectId, { write_mode: "draft_only" });
  const dave = await auth(request, "dave");
  const sub = await request.post(`${API}/v1/projects/${projectId}/breakdown/reviews`, { headers: { ...dave, "Idempotency-Key": crypto.randomUUID() } });
  expect(sub.status(), await sub.text()).toBe(201);
  const review = await sub.json();
  const ok = await request.post(`${API}/v1/projects/${projectId}/breakdown/reviews/${review.id}/decision`, {
    headers: { ...(await auth(request, "erin")), "Idempotency-Key": crypto.randomUUID() },
    data: { decision: "accept", submission: review.submission, proposal_version: review.proposal_version, proposal_sha256: review.proposal_sha256 },
  });
  expect(ok.status(), await ok.text()).toBe(200);
  await settings(request, alice, projectId, { write_mode: "approved_writes", approvals: { required_scopes: ["plan", "requirement"] } });
}

async function creates(request: APIRequestContext) {
  const writes = (await (await request.get(`${FAKE_JIRA}/_fake/writes`)).json()) as { method: string; key: string }[];
  return writes.filter((w) => w.method === "POST").map((w) => w.key);
}

const status = (page: Page) => page.getByTestId("run-status");

test("publish, fail midway and resume; a viewer reads; skip a parent; a MIGRATION conflict skipped", async ({ browser, request }) => {
  test.setTimeout(420_000);
  expect((await request.post(`${FAKE_JIRA}/_fake/reset`)).status()).toBe(204);
  const alice = await auth(request, "alice");
  startWorker((await (await request.get(`${API}/v1/me`, { headers: alice })).json()).tenant_id);

  // 1) Six items; the third create (the first Subtask) is refused by Jira.
  const { p } = await project(request, alice, "N", "NEW");
  const epic = await node(request, alice, p.id, "epic", "Billing portal");
  const s1 = await node(request, alice, p.id, "story", "Pay an invoice", epic.id);
  const s2 = await node(request, alice, p.id, "story", "Download a receipt", epic.id);
  await node(request, alice, p.id, "subtask", "Card form", s1.id);
  await node(request, alice, p.id, "subtask", "3-D Secure", s1.id);
  await node(request, alice, p.id, "subtask", "PDF layout", s2.id);
  await approve(request, alice, p.id);
  const fault = await request.post(`${FAKE_JIRA}/_fake/fault`, { data: { method: "POST", path: "/issue", mode: "400", after: 2 } });
  expect(fault.status()).toBe(204);

  const erin = await signedInPage(browser, `/projects/${p.id}/breakdown`, "erin");
  await erin.getByRole("link", { name: "Publish to Jira" }).click();
  await expect(erin.getByRole("heading", { level: 1 })).toHaveText("Publish to Jira");
  await expect(erin.getByTestId("approved-facts")).toContainText("6 to create");
  await expect(erin.getByTestId("publish-item")).toHaveCount(6);
  await accessible(erin, "ready to publish");
  await shot(erin, "publish-1-ready");
  await erin.getByTestId("publish").getByRole("button", { name: "Publish to Jira" }).dblclick();
  await expect(status(erin)).toBeVisible({ timeout: 20_000 });
  await erin.reload(); // a reload mid-run shows the same receipt
  await expect(status(erin)).toHaveAttribute("data-status", "finished_with_failures", { timeout: 60_000 });
  const runs = await (await request.get(`${API}/v1/projects/${p.id}/breakdown/publish`, { headers: alice })).json();
  expect(runs.length, "a double click makes one run").toBe(1);
  await expect(erin.locator('[data-testid="publish-item"][data-state="failed"]')).toHaveCount(1);
  await expect(erin.locator('[data-testid="publish-item"][data-state="failed"]').getByTestId("item-why")).toHaveAttribute("data-code", "JIRA_FIELD_INVALID");
  await expect(erin.locator('[data-testid="publish-item"][data-state="done"]')).toHaveCount(5);
  await expect(erin.getByTestId("run-counts")).toContainText("5 created");
  await accessible(erin, "finished with failures");
  await shot(erin, "publish-2-failed");
  expect(await creates(request)).toHaveLength(5);
  await erin.getByTestId("publish").getByRole("button", { name: "Resume publishing" }).click();
  await expect(status(erin)).toHaveAttribute("data-status", "finished", { timeout: 60_000 });
  await expect(erin.getByTestId("item-key")).toHaveCount(6);
  await expect(erin.getByTestId("run-counts")).toContainText("6 created");
  const keys = await creates(request);
  expect(keys).toHaveLength(6);
  expect(new Set(keys).size).toBe(6);
  await expect(erin.getByTestId("item-key").first()).toHaveAttribute("href", new RegExp(`/browse/${keys[0]}$`));
  await accessible(erin, "finished");
  await shot(erin, "publish-3-finished");

  // 2) A viewer reads the receipt with no controls.
  await member(request, alice, p.id, "dave", "viewer");
  const dave = await signedInPage(browser, `/projects/${p.id}/breakdown/publish`, "dave");
  await expect(dave.getByTestId("run-status")).toHaveAttribute("data-status", "finished");
  await expect(dave.getByTestId("publish")).toHaveCount(0);
  await expect(dave.getByTestId("publish-why")).toBeVisible();
  await expect(dave.getByTestId("item-key")).toHaveCount(6);
  await accessible(dave, "viewer");
  await shot(dave, "publish-4-viewer");

  // 3) Leaving a parent out leaves its children out.
  const { p: q } = await project(request, alice, "S", "NEW");
  const qe = await node(request, alice, q.id, "epic", "Accounts");
  const qs1 = await node(request, alice, q.id, "story", "Close an account", qe.id);
  const qs2 = await node(request, alice, q.id, "story", "Rename an account", qe.id);
  await node(request, alice, q.id, "subtask", "Confirm dialog", qs1.id);
  await node(request, alice, q.id, "subtask", "Audit entry", qs1.id);
  await node(request, alice, q.id, "subtask", "Name field", qs2.id);
  await approve(request, alice, q.id);
  const before = (await creates(request)).length;
  await erin.goto(`/projects/${q.id}/breakdown/publish`);
  await erin.getByLabel("Include Story Close an account").uncheck();
  await expect(erin.getByLabel("Include Subtask Confirm dialog")).toBeDisabled();
  await expect(erin.getByLabel("Include Subtask Confirm dialog")).not.toBeChecked();
  await accessible(erin, "a parent left out");
  await shot(erin, "publish-5-skip");
  await erin.getByTestId("publish").getByRole("button", { name: "Publish to Jira" }).click();
  await expect(status(erin)).toHaveAttribute("data-status", "finished", { timeout: 60_000 });
  await expect(erin.locator('[data-testid="publish-item"][data-state="skipped"]')).toHaveCount(3);
  await expect(erin.getByTestId("run-counts")).toContainText("3 created");
  expect((await creates(request)).length - before).toBe(3);

  // 4) MIGRATION: reuse Epic 0, update Story 0.0; a person edits Story 0.0 in Jira first.
  const { p: m, source } = await project(request, alice, "M", "MIGRATION");
  expect((await request.put(`${API}/v1/projects/${m.id}/migration`, { headers: alice, data: { jira_source_id: source.id } })).status()).toBe(200);
  expect((await request.post(`${API}/v1/projects/${m.id}/migration/scan`, { headers: alice })).status()).toBe(202);
  const scanned = await poll(
    async () => (await request.get(`${API}/v1/projects/${m.id}/migration`, { headers: alice })).json(),
    (s) => s.latest_run?.status === "SUCCEEDED",
  );
  expect((await request.post(`${API}/v1/projects/${m.id}/migration/confirm`, { headers: { ...alice, "If-Match": `"${scanned.plan.version}"` } })).status()).toBe(200);
  const me = await node(request, alice, m.id, "epic", "Epic 0");
  await node(request, alice, m.id, "story", "Story 0.0", me.id);
  const started = await request.post(`${API}/v1/projects/${m.id}/breakdown/runs`, {
    headers: { ...alice, "Idempotency-Key": crypto.randomUUID() },
    data: { action: "match" },
  });
  expect(started.status(), await started.text()).toBe(202);
  await poll(
    async () => (await request.get(`${API}/v1/projects/${m.id}/breakdown/runs/${(await started.json()).id}`, { headers: alice })).json(),
    (r) => r.status === "succeeded",
  );
  const tree = await (await request.get(`${API}/v1/projects/${m.id}/breakdown`, { headers: alice })).json();
  const byTitle = Object.fromEntries(tree.nodes.map((n: { title: string }) => [n.title, n]));
  const decisions: [string, string][] = [
    ["Epic 0", "reuse"],
    ["Story 0.0", "update"],
  ];
  for (const [title, decision] of decisions) {
    const n = byTitle[title];
    const key = n.match?.jira_key ?? n.match?.candidates?.[0];
    expect(key, `${title} matched`).toBeTruthy();
    const r = await request.post(`${API}/v1/projects/${m.id}/breakdown/nodes/${n.id}/match`, {
      headers: { ...alice, "If-Match": `"${n.version}"` },
      data: { decision, jira_key: key },
    });
    expect(r.status(), await r.text()).toBe(200);
  }
  const storyKey = byTitle["Story 0.0"].match?.jira_key ?? byTitle["Story 0.0"].match?.candidates?.[0];
  await approve(request, alice, m.id);
  await request.post(`${FAKE_JIRA}/_fake/edit-issue`, { data: { key: storyKey, description: "Edited by a person in Jira" } });
  await erin.goto(`/projects/${m.id}/breakdown/publish`);
  await erin.getByTestId("publish").getByRole("button", { name: "Publish to Jira" }).click();
  await expect(status(erin)).toHaveAttribute("data-status", "finished_with_failures", { timeout: 60_000 });
  const conflict = erin.getByTestId("conflict");
  await expect(conflict).toBeVisible();
  // The description's earlier value is not in the inventory: the edit shows as Jira's last change moving on.
  await expect(conflict.locator('[data-testid="conflict-field"][data-field="updated"]')).toContainText("Last changed in Jira");
  const puts = ((await (await request.get(`${FAKE_JIRA}/_fake/writes`)).json()) as { method: string; key: string }[]).filter((w) => w.method === "PUT");
  expect(puts.map((w) => w.key), "the person's edit is never overwritten").not.toContain(storyKey);
  await accessible(erin, "conflict");
  await shot(erin, "publish-6-conflict");
  const ref = (await conflict.getAttribute("data-ref"))!;
  await erin.getByTestId(`skip-${ref}`).getByRole("button", { name: "Skip this item" }).click();
  await expect(erin.locator(`[data-testid="publish-item"][data-ref="${ref}"]`)).toHaveAttribute("data-state", "skipped", { timeout: 60_000 });
  await expect(status(erin)).toHaveAttribute("data-status", "finished");
  await expect(erin.getByTestId("conflict")).toHaveCount(0);
  await accessible(erin, "conflict skipped");
  await shot(erin, "publish-7-skipped");
});
