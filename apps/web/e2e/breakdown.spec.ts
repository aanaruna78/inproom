import { spawn, type ChildProcess } from "node:child_process";

import AxeBuilder from "@axe-core/playwright";
import { expect, test, type APIRequestContext, type Browser, type Page } from "@playwright/test";

/**
 * INPROOM-316 / story INPROOM-47: the Breakdown page against the real API, worker and database; the model is
 * the fake on :18093 (`--requirements`, which also answers the breakdown tasks), Jira the fake on :18091.
 * 1) NEW project: generate from an approved baseline, review, accept; each Story has its plan, criteria and
 *    tests; nothing is written to Jira.
 * 2) A one-line Epic expanded into Stories, a one-line Story into Subtasks; the author's text unchanged.
 * 3) Regenerate after an edit: before and after, the human field not preselected.
 * 4) MIGRATION project with a matching Epic in Jira: the match shown, reuse decided, the plan preview.
 * Axe on every screen; screenshots.
 */

const SHOTS = process.env.E2E_SCREENSHOT_DIR;
const API = "http://localhost:8000";
const MODEL = "http://localhost:18093";
const FAKE_JIRA = "http://localhost:18091";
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

async function until(page: Page, check: () => Promise<void>, timeout = 60_000) {
  await expect(async () => {
    await page.reload();
    await check();
  }).toPass({ timeout });
}

/** Starts a run by `click` and waits until that new run (not the previous one) has succeeded. */
async function ran(page: Page, click: () => Promise<void>) {
  const run = page.getByTestId("run");
  const before = (await run.count()) ? await run.getAttribute("data-run-id") : null;
  await click();
  await until(page, async () => {
    expect(await page.getByTestId("run").getAttribute("data-run-id", { timeout: 1_000 })).not.toBe(before);
    await expect(page.getByTestId("run-status")).toHaveAttribute("data-status", "succeeded", { timeout: 1_000 });
  });
}

let worker: ChildProcess | undefined;
test.afterAll(() => {
  try {
    if (worker?.pid) process.kill(-worker.pid, "SIGTERM");
  } catch {
    /* already gone */
  }
});

const run = Date.now().toString(36).slice(-5);

async function project(request: APIRequestContext, alice: Record<string, string>, mode: "NEW" | "MIGRATION", tag: string) {
  const w = await request.post(`${API}/v1/workspaces`, { headers: alice, data: { slug: `bd${tag.toLowerCase()}-${run}`, name: `Breakdown ${tag} ${run}` } });
  expect(w.status(), await w.text()).toBe(201);
  const created = await request.post(`${API}/v1/workspaces/${(await w.json()).id}/projects`, {
    headers: alice,
    data: { key: `B${tag}${run.toUpperCase().replace(/[^A-Z0-9]/g, "")}`.slice(0, 10), name: `Breakdown ${tag} ${run}`, mode },
  });
  expect(created.status(), await created.text()).toBe(201);
  return created.json();
}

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

async function poll<T>(get: () => Promise<T>, done: (v: T) => boolean, timeout = 60_000): Promise<T> {
  const end = Date.now() + timeout;
  for (;;) {
    const v = await get();
    if (done(v) || Date.now() > end) return v;
    await new Promise((r) => setTimeout(r, 500));
  }
}

/** A draft analysed by the fake model, every requirement confirmed, approved: the baseline's id. */
async function approvedBaseline(request: APIRequestContext, headers: Record<string, string>, projectId: string) {
  const reqs = `${API}/v1/projects/${projectId}/requirements`;
  const created = await request.post(reqs, {
    headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
    data: { title: "Sign-in", text: "Users sign in with the company SSO.\n\nAfter 30 minutes without activity the session ends." },
  });
  expect(created.status(), await created.text()).toBe(201);
  const draft = await created.json();
  const analysis = await request.post(`${reqs}/${draft.id}/analyses`, {
    headers: { ...headers, "Idempotency-Key": crypto.randomUUID() },
    data: { revision: draft.revision },
  });
  expect(analysis.status(), await analysis.text()).toBe(202);
  const queued = await analysis.json();
  const a = await poll(
    async () => (await request.get(`${reqs}/${draft.id}/analyses/${queued.id}`, { headers })).json(),
    (x) => x.status === "succeeded" || x.status === "failed",
  );
  expect(a.status).toBe("succeeded");
  for (const item of a.requirements) {
    const r = await request.patch(`${reqs}/${draft.id}/analyses/${a.id}/items/${item.id}`, {
      headers: { ...headers, "If-Match": `"${item.version}"` },
      data: { review: "confirmed" },
    });
    expect(r.status()).toBe(200);
  }
  const d = await (await request.get(`${reqs}/${draft.id}`, { headers })).json();
  const approved = await request.post(`${reqs}/${draft.id}/approve`, { headers: { ...headers, "If-Match": `"${d.version}"` } });
  expect(approved.status()).toBe(201);
  return { baselineId: (await approved.json()).id as string, draftId: draft.id as string };
}

const panel = (page: Page) => page.getByTestId("node-panel");
const nodeLink = (page: Page, title: string) => page.getByTestId("node-link").filter({ hasText: title }).first();

/** Opens a node and waits until the panel shows it (a click before the navigation lands acts on the old one). */
async function open(page: Page, link: ReturnType<Page["locator"]>) {
  const title = (await link.innerText()).replace(/^(Epic|Story|Subtask)\s*/, "").trim();
  await link.click();
  await expect(page.locator("#node")).toContainText(title);
}

test("generate, review and accept; expand one-liners; regenerate after an edit; match an existing Jira Epic", async ({ browser, request }) => {
  test.setTimeout(420_000);
  expect((await request.get(`${MODEL}/_fake/health`)).ok()).toBe(true);
  expect((await request.post(`${FAKE_JIRA}/_fake/reset`)).status()).toBe(204);
  const alice = await auth(request, "alice");
  const tenantId = (await (await request.get(`${API}/v1/me`, { headers: alice })).json()).tenant_id;
  const fresh = await project(request, alice, "NEW", "N");
  const viewer = await (await request.get(`${API}/v1/me`, { headers: await auth(request, "erin") })).json();
  await request.put(`${API}/v1/projects/${fresh.id}/members/${viewer.user_id}`, { headers: alice, data: { roles: ["viewer"] } });
  startWorker(tenantId);
  const { draftId } = await approvedBaseline(request, alice, fresh.id);
  const jiraBefore = (await (await request.get(`${FAKE_JIRA}/_fake/calls`)).json().catch(() => [])) as unknown[];

  // 1) From the approved baseline to the Breakdown page; generate; review; accept.
  const page = await signedInPage(browser, `/projects/${fresh.id}/requirements/${draftId}`, "alice");
  await page.getByTestId("breakdown-link").click();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Breakdown");
  await accessible(page, "empty breakdown");
  await shot(page, "breakdown-1-empty");
  await ran(page, () => page.getByTestId("generate").getByRole("button", { name: "Generate suggestions" }).click());
  const proposedEpic = page.locator('[data-testid="proposed"][data-kind="epic"]').first();
  await expect(proposedEpic).toContainText("Core capability");
  await expect(page.locator('[data-testid="proposed"][data-kind="story"]')).toHaveCount(2);
  await accessible(page, "suggestions");
  await shot(page, "breakdown-2-suggestions");
  await proposedEpic.getByRole("button", { name: /^Accept with 2 below$/ }).click();
  await expect(page.locator('[data-testid="node"][data-kind="story"]')).toHaveCount(2);
  await expect(page.getByTestId("proposed")).toHaveCount(0);
  await expect(page.getByTestId("coverage")).toContainText("2 of 2 requirements");
  await open(page, page.locator('[data-testid="node"][data-kind="story"]').first().getByTestId("node-link"));
  await expect(panel(page).getByTestId("field-implementation_plan")).toBeVisible();
  await expect(panel(page).getByTestId("field-acceptance_criteria")).toBeVisible();
  await expect(panel(page).getByTestId("field-tests")).toBeVisible();
  await expect(panel(page).getByTestId("node-sources")).toContainText("Baseline requirement");
  await expect(page.getByTestId("plan-no-writes")).toContainText("0 Jira writes");
  await accessible(page, "accepted story");
  await shot(page, "breakdown-3-story");

  // 2) A one-line Epic, expanded into Stories; one Story expanded into Subtasks; the author's text stays.
  const add = page.getByTestId("add-epic");
  await add.getByLabel("Epic title").fill("Audit trail");
  await add.getByLabel(/What it is about/).fill("Keep a record of every approval.");
  await add.getByRole("button", { name: "Add Epic" }).click();
  await open(page, nodeLink(page, "Audit trail"));
  await expect(panel(page).getByTestId("original-description")).toContainText("Keep a record of every approval.");
  await ran(page, () => panel(page).getByTestId("expand").getByRole("button").click());
  const under = page.locator('[data-testid="node"]', { hasText: "Audit trail" }).first();
  await expect(under.locator('[data-testid="proposed"][data-kind="story"]')).toHaveCount(3);
  await under.locator('[data-testid="proposed"][data-kind="story"]').first().getByRole("button", { name: "Accept", exact: true }).click();
  await expect(under.locator('[data-testid="node"][data-kind="story"]')).toHaveCount(1);
  await open(page, under.locator('[data-testid="node"][data-kind="story"]').getByTestId("node-link"));
  await ran(page, () => panel(page).getByTestId("expand").getByRole("button").click());
  await expect(page.locator('[data-testid="proposed"][data-kind="subtask"]')).toHaveCount(3);
  await open(page, nodeLink(page, "Audit trail"));
  await expect(panel(page).getByTestId("original-description")).toContainText("Keep a record of every approval.");
  await accessible(page, "expanded");
  await shot(page, "breakdown-4-expanded");

  // 3) Edit the description, regenerate: before and after per field; the field you wrote is not preselected.
  const edit = panel(page).getByTestId("edit-node");
  await edit.getByLabel("Description").fill("Every approval is recorded with who and when.");
  await edit.getByRole("button", { name: "Save" }).click();
  await expect(edit.getByTestId("edit-node-success")).toBeVisible();
  await ran(page, () => panel(page).getByTestId("regenerate").getByRole("button").click());
  await open(page, nodeLink(page, "Audit trail"));
  const human = panel(page).locator('[data-testid="patch-field"][data-field="description"]');
  await expect(human).toHaveAttribute("data-human", "true");
  await expect(human.getByRole("checkbox")).not.toBeChecked();
  await expect(panel(page).locator('[data-testid="patch-field"]:not([data-human]) input').first()).toBeChecked();
  await accessible(page, "regenerate diff");
  await shot(page, "breakdown-5-diff");
  await panel(page).getByTestId("patch-accept").getByRole("button", { name: "Accept the chosen changes" }).click();
  await expect(panel(page).getByTestId("node-fields")).toContainText("Every approval is recorded with who and when.");

  // Keyboard: the tree's links and the forms are reachable and operable without a mouse.
  await page.getByTestId("node-link").first().focus();
  await page.keyboard.press("Enter");
  await expect(panel(page)).toBeVisible();

  // The viewer reads but cannot change anything.
  const erin = await signedInPage(browser, `/projects/${fresh.id}/breakdown`, "erin");
  await expect(erin.getByTestId("node").first()).toBeVisible();
  await expect(erin.getByTestId("generate")).toHaveCount(0);
  await expect(erin.getByTestId("add-epic")).toHaveCount(0);
  await accessible(erin, "viewer");

  // 4) MIGRATION: the fake Jira's LEG has "Epic 0"; a hand-written Epic of that name is recognized.
  const legacy = await project(request, alice, "MIGRATION", "M");
  const connection = await (
    await request.post(`${API}/v1/connections`, {
      headers: alice,
      data: { provider: "jira", display_name: `Jira ${run}`, base_url: FAKE_JIRA, email: EMAIL, token: VALID_TOKEN },
    })
  ).json();
  const source = await (await request.put(`${API}/v1/projects/${legacy.id}/sources/jira/${connection.id}:LEG`, { headers: alice })).json();
  expect((await request.put(`${API}/v1/projects/${legacy.id}/migration`, { headers: alice, data: { jira_source_id: source.id } })).status()).toBe(200);
  expect((await request.post(`${API}/v1/projects/${legacy.id}/migration/scan`, { headers: alice })).status()).toBe(202);
  const scanned = await poll(
    async () => (await request.get(`${API}/v1/projects/${legacy.id}/migration`, { headers: alice })).json(),
    (s) => s.latest_run?.status === "SUCCEEDED",
  );
  const confirmed = await request.post(`${API}/v1/projects/${legacy.id}/migration/confirm`, {
    headers: { ...alice, "If-Match": `"${scanned.plan.version}"` },
  });
  expect(confirmed.status()).toBe(200);
  const settings = await (await request.get(`${API}/v1/projects/${legacy.id}/settings`, { headers: alice })).json();
  await request.put(`${API}/v1/projects/${legacy.id}/settings`, {
    headers: { ...alice, "If-Match": `"${settings.version}"` },
    data: { settings: { write_mode: "draft_only" } },
  });
  const m = await signedInPage(browser, `/projects/${legacy.id}/breakdown`, "alice");
  await expect(m.getByTestId("breakdown-facts")).toContainText("Migration project");
  const addM = m.getByTestId("add-epic");
  await addM.getByLabel("Epic title").fill("Epic 0");
  await addM.getByRole("button", { name: "Add Epic" }).click();
  await expect(m.locator('[data-testid="plan-blockers"], [data-testid="plan-items"]').first()).toBeVisible();
  await ran(m, () => m.getByTestId("match-all").getByRole("button", { name: "Match with Jira" }).click());
  await expect(m.getByTestId("match-marker")).toContainText("Already in Jira");
  await open(m, nodeLink(m, "Epic 0"));
  await expect(panel(m).getByTestId("match-classification")).toHaveAttribute("data-classification", "reuse");
  await expect(panel(m).getByTestId("match-classification")).toContainText("LEG-1");
  await accessible(m, "match");
  await shot(m, "breakdown-6-match");
  const decide = panel(m).getByTestId("match-decide");
  await decide.getByLabel("Decision").selectOption("reuse");
  await decide.getByRole("button", { name: "Decide" }).click();
  await expect(decide.getByTestId("match-decide-success")).toContainText("LEG-1");
  await expect(panel(m).getByTestId("match-decision")).toContainText("Reuse the Jira issue");
  const item = m.getByTestId("plan-item").filter({ hasText: "Epic 0" });
  await expect(item).toHaveAttribute("data-action", "reuse");
  await expect(m.getByTestId("plan-counts")).toContainText("1 to reuse");
  await expect(m.getByTestId("plan-no-writes")).toContainText("0 Jira writes");
  await accessible(m, "plan preview");
  await shot(m, "breakdown-7-plan");

  // Nothing reached Jira but reads.
  const jiraAfter = (await (await request.get(`${FAKE_JIRA}/_fake/calls`)).json().catch(() => [])) as { method?: string; path?: string }[];
  const writes = jiraAfter.slice(jiraBefore.length).filter((c) => c.method && c.method !== "GET" && !String(c.path).includes("/search"));
  expect(writes).toEqual([]);
});
