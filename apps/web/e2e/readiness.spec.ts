import AxeBuilder from "@axe-core/playwright";
import { spawn, type ChildProcess } from "node:child_process";
import { expect, test, type APIRequestContext, type Browser, type Page } from "@playwright/test";

/**
 * INPROOM-358 / story INPROOM-52: story readiness, against the real API, worker and database; Jira is the fake
 * on :18091 with its RDY readiness scenario (POST /_fake/readiness-scenario), the model the fake on :18093.
 * 1) A developer opens Readiness from the project page: the active sprint is chosen, nothing analysed yet;
 *    Analyse runs, the page follows the run, then shows the groups with the run's counts.
 * 2) RDY-13 conflicts with an uploaded document: the finding cites the story and the document, which links to
 *    the Knowledge Explorer. RDY-4 is in a cycle. The developer has no override control.
 * 3) A product owner marks RDY-7 ready with a reason. The story then changes in Jira and is synced: the page
 *    says the override lapsed and the story changed since, and its status is Needs review again.
 * Axe at each state; screenshots.
 */

const SHOTS = process.env.E2E_SCREENSHOT_DIR;
const API = "http://localhost:8000";
const FAKE_JIRA = "http://localhost:18091";
const MODEL = "http://localhost:18093";
const TOKEN_URL = "http://localhost:18080/realms/inproom/protocol/openid-connect/token";
const EMAIL = "bot@acme.example";
const VALID_TOKEN = "ATATT3xFfGF0VALID00000000000000000000000000000000000000000000000000000000=AB12CD34";
const REFUNDS = "# Refunds\n\nCredit notes are never issued automatically: every refund is approved by finance first.\n";
const RDY = { "RDY-4": "30404", "RDY-7": "30407", "RDY-13": "30413" };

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

async function poll<T>(get: () => Promise<T>, done: (v: T) => boolean, timeout = 90_000): Promise<T> {
  const end = Date.now() + timeout;
  for (;;) {
    const v = await get();
    if (done(v)) return v;
    if (Date.now() > end) throw new Error(`timed out: ${JSON.stringify(v).slice(0, 800)}`);
    await new Promise((r) => setTimeout(r, 1000));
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
      model: "fake-requirements",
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
      INPROOM_SYNC_INTERVAL_SECONDS: "600",
      INPROOM_HEALTH_INTERVAL_SECONDS: "600",
      INPROOM_JIRA_ALLOWED_HOSTS: `*.atlassian.net,${FAKE_JIRA}`,
      INPROOM_MODELS: JSON.stringify(models),
      INPROOM_MODEL_KEY_MAIN: "sk-canary-" + "k".repeat(30),
      INPROOM_MODEL_ALLOWED_HOSTS: MODEL,
      INPROOM_MODEL_LOCAL_ALLOWED_HOSTS: MODEL,
    },
    stdio: "ignore",
  });
}

type H = Record<string, string>;
type Story = { status: string; effective_status: string; stale: { story: boolean }; override: { lapsed: boolean } | null };

async function member(request: APIRequestContext, owner: H, projectId: string, user: string, role: string) {
  const me = await (await request.get(`${API}/v1/me`, { headers: await auth(request, user) })).json();
  const r = await request.put(`${API}/v1/projects/${projectId}/members/${me.user_id}`, { headers: owner, data: { roles: [role] } });
  expect(r.status(), await r.text()).toBe(200);
}

const group = (page: Page, status: string) => page.getByTestId(`group-${status}`);
const storyRow = (page: Page, key: string) => page.getByTestId("story-row").filter({ has: page.getByRole("rowheader", { name: key, exact: true }) });

test("readiness: analyse a sprint, read the groups, a conflict and a cycle, an override that lapses", async ({ browser, request }) => {
  test.setTimeout(420_000);
  expect((await request.get(`${MODEL}/_fake/health`)).ok()).toBe(true);
  expect((await request.post(`${FAKE_JIRA}/_fake/reset`)).status()).toBe(204);
  expect((await request.post(`${FAKE_JIRA}/_fake/readiness-scenario`)).status()).toBe(204);
  const alice = await auth(request, "alice");
  const me = await (await request.get(`${API}/v1/me`, { headers: alice })).json();
  startWorker(me.tenant_id);

  const w = await request.post(`${API}/v1/workspaces`, { headers: alice, data: { slug: `rdy-${run}`, name: `Readiness ${run}` } });
  expect(w.status(), await w.text()).toBe(201);
  const created = await request.post(`${API}/v1/workspaces/${(await w.json()).id}/projects`, {
    headers: alice,
    data: { key: `R${run.toUpperCase().replace(/[^A-Z0-9]/g, "")}`.slice(0, 10), name: `Readiness ${run}`, mode: "NEW" },
  });
  expect(created.status(), await created.text()).toBe(201);
  const p = await created.json();
  const connection = await (
    await request.post(`${API}/v1/connections`, {
      headers: alice,
      data: { provider: "jira", display_name: `Jira readiness ${run}`, base_url: FAKE_JIRA, email: EMAIL, token: VALID_TOKEN },
    })
  ).json();
  const source = await request.put(`${API}/v1/projects/${p.id}/sources/jira/${connection.id}:RDY`, { headers: alice });
  expect(source.status(), await source.text()).toBe(200);
  await member(request, alice, p.id, "dave", "developer");
  await member(request, alice, p.id, "erin", "product_owner");

  // A project document the model checks the stories against.
  const up = await request.post(`${API}/v1/projects/${p.id}/documents`, {
    headers: alice,
    multipart: { file: { name: "refunds.md", mimeType: "text/markdown", buffer: Buffer.from(REFUNDS) } },
  });
  expect(up.status(), await up.text()).toBe(201);

  // The first sync reads the sprints and builds the issue facts and links; the document is parsed.
  const listing = await poll(
    async () => (await request.get(`${API}/v1/projects/${p.id}/sprints`, { headers: alice })).json(),
    (l) => l.sources?.[0]?.facts_ready === true && l.boards?.length > 0,
  );
  const sourceId: string = listing.sources[0].source_id;
  await poll(
    async () =>
      (
        await request.post(`${API}/v1/projects/${p.id}/knowledge/retrieve`, {
          headers: alice,
          data: { query: "credit notes refund", mode: "keyword" },
        })
      ).json(),
    (r) => (r.items ?? []).length > 0,
  );

  // 1) A developer analyses the active sprint.
  const dev = await signedInPage(browser, `/projects/${p.id}`, "dave");
  await dev.getByTestId("readiness-link").click();
  await expect(dev.getByRole("heading", { level: 1, name: "Readiness" })).toBeVisible();
  await expect(dev.locator("#scope option:checked")).toHaveText("RDY Sprint 1 — Active");
  await expect(dev.getByTestId("no-run")).toContainText("not been analysed yet");
  await accessible(dev, "not analysed");
  await shot(dev, "readiness-1-not-analysed");
  await dev.getByTestId("analyse").getByRole("button", { name: "Analyse" }).click();
  await expect(dev.getByTestId("readiness-run")).toBeVisible();
  await expect(dev.getByTestId("run-status")).toHaveText(/Finished/, { timeout: 120_000 });
  const runs = await (await request.get(`${API}/v1/projects/${p.id}/readiness/runs?scope=sprint`, { headers: alice })).json();
  const counts = runs.items[0].counts;
  expect(counts.review + counts.clarification + counts.ready).toBe(10);
  expect(counts.model_calls).toBeGreaterThan(0);
  for (const s of ["review", "clarification", "ready"]) await expect(dev.getByTestId(`group-${s}-count`)).toHaveText(String(counts[s]));
  await expect(dev.getByTestId("run-notes")).toContainText("2 issues that are not stories were not analysed");
  await expect(dev.getByTestId("readiness-run")).not.toContainText(/[0-9a-f]{8}-[0-9a-f]{4}-/);
  await expect(dev.getByTestId("rules-only")).toHaveCount(0);
  await expect(storyRow(dev, "RDY-4")).toContainText("In a cycle");
  await expect(storyRow(dev, "RDY-7")).toContainText("Blocked");
  await expect(dev.getByText("RDY-10")).toHaveCount(0); // withheld by its security level
  await accessible(dev, "groups");
  await shot(dev, "readiness-2-groups");

  // 2) RDY-13 conflicts with the refunds document; RDY-4 is in a cycle; no override for a developer.
  await group(dev, "review").getByRole("link", { name: "RDY-13", exact: true }).click();
  const detail = dev.getByTestId("story-detail");
  await expect(detail).toContainText("RDY-13");
  const conflict = dev.getByTestId("finding-conflict");
  await expect(conflict).toContainText("Conflicts with a document");
  await expect(conflict.getByTestId("citation").filter({ hasText: "RDY-13" }).first()).toBeVisible();
  const doc = conflict.getByTestId("citation").filter({ hasText: "refunds" }).getByRole("link");
  await expect(doc).toHaveAttribute("href", /\/knowledge\?item=upload/);
  await expect(dev.getByTestId("override")).toHaveCount(0);
  await accessible(dev, "conflict");
  await shot(dev, "readiness-3-conflict");
  await storyRow(dev, "RDY-4").getByRole("link", { name: "RDY-4", exact: true }).click();
  await expect(dev.getByTestId("story-cycle")).toContainText("RDY-4");
  await expect(dev.getByTestId("story-cycle")).toContainText("RDY-5");
  await expect(dev.getByTestId("story-cycle")).toContainText("RDY-6");
  await expect(dev.getByTestId("finding-cycle")).toBeVisible();
  await shot(dev, "readiness-4-cycle");

  // 3) A product owner marks RDY-7 ready; a change in Jira lapses it.
  const po = await signedInPage(browser, `/projects/${p.id}/readiness?story=${RDY["RDY-7"]}`, "erin");
  await expect(po.getByTestId("story-status")).toHaveText("Needs review");
  const form = po.getByTestId("override-form");
  await form.getByLabel("Why is it ready anyway?").fill("The ledger export ships first in this sprint; agreed in refinement.");
  await form.getByRole("button", { name: "Mark ready" }).click();
  await expect(po.getByTestId("override-active")).toContainText("agreed in refinement");
  await expect(po.getByTestId("override-active")).not.toContainText(/[0-9a-f]{8}-[0-9a-f]{4}-/); // a name, never an id
  await expect(po.getByTestId("story-status")).toHaveText("Ready");
  await expect(po.getByTestId("withdraw-override")).toBeVisible();
  await accessible(po, "override");
  await shot(po, "readiness-5-override");

  expect((await request.post(`${FAKE_JIRA}/_fake/edit-issue`, { data: { key: "RDY-7", description: "Needs the ledger export, now also for credit notes." } })).status()).toBe(204);
  const sync = await request.post(`${API}/v1/projects/${p.id}/sources/jira/${sourceId}/reconcile`, { headers: alice, data: { full: false } });
  expect(sync.status(), await sync.text()).toBe(202);
  await poll(
    async () => (await (await request.get(`${API}/v1/projects/${p.id}/readiness/stories/${RDY["RDY-7"]}`, { headers: alice })).json()) as Story,
    (s) => s.stale?.story === true,
  );
  await po.reload();
  await expect(po.getByTestId("override-lapsed")).toContainText("has changed in Jira since");
  await expect(po.getByTestId("story-stale")).toContainText("the story changed in Jira");
  await expect(po.getByTestId("story-status")).toHaveText("Needs review");
  await expect(po.getByTestId("override-form")).toBeVisible(); // it can be marked ready again, for the new revision
  await accessible(po, "lapsed");
  await shot(po, "readiness-6-lapsed");

  expect((await request.post(`${FAKE_JIRA}/_fake/reset`)).status()).toBe(204);
});
