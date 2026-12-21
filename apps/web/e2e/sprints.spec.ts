import AxeBuilder from "@axe-core/playwright";
import { spawn, type ChildProcess } from "node:child_process";
import { expect, test, type APIRequestContext, type Browser, type Page } from "@playwright/test";

/**
 * INPROOM-353 / story INPROOM-51: the sprint board, against the real API, worker and database; Jira is the fake
 * on :18091 with its SPR sprint scenario (POST /_fake/sprint-scenario).
 * 1) The owner opens Sprints from the project page: the active sprint by default, its goal, totals, statuses per
 *    category (a custom status under In progress), what is hidden as counts only (one secured issue, one issue of
 *    another Jira project), carry-over, allocation per person with Unassigned last and per team; a person's
 *    count filters the issues; 56 issues page as 50 + 6; the future and closed sprints and the other board's
 *    sprint can be chosen.
 * 2) Jira's sprint read fails: Refresh now queues a sync; the board keeps the last sprints and says the read
 *    failed.
 * 3) A developer reads the board with no Refresh control, and the secured issue appears nowhere.
 * Axe at each state; screenshots.
 */

const SHOTS = process.env.E2E_SCREENSHOT_DIR;
const API = "http://localhost:8000";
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
  worker = spawn("uv", ["run", "python", "-m", "app.worker", "--poll", "1", "--tick", "1", "--tenant", tenantId], {
    cwd: "../api",
    detached: true,
    env: {
      ...process.env,
      INPROOM_SYNC_INTERVAL_SECONDS: "600",
      INPROOM_HEALTH_INTERVAL_SECONDS: "600",
      INPROOM_JIRA_ALLOWED_HOSTS: `*.atlassian.net,${FAKE_JIRA}`,
    },
    stdio: "ignore",
  });
}

type H = Record<string, string>;
type Listing = {
  sources: { facts_ready: boolean; sprint_read: { read_at: string | null; error: { code: string } | null } }[];
  boards: { name: string; sprints: { id: string; name: string }[] }[];
};

async function sprints(request: APIRequestContext, h: H, projectId: string): Promise<Listing> {
  const r = await request.get(`${API}/v1/projects/${projectId}/sprints`, { headers: h });
  expect(r.status(), await r.text()).toBe(200);
  return r.json();
}

const table = (page: Page, id: string) => page.getByTestId(id).locator("tbody tr");
const row = (page: Page, id: string, name: string) => page.getByTestId(id).locator("tbody tr").filter({ has: page.getByRole("rowheader", { name, exact: true }) });

test("the sprint board: summary, allocation, filters, paging, sprint choice, a failed read; a developer reads", async ({ browser, request }) => {
  test.setTimeout(420_000);
  expect((await request.post(`${FAKE_JIRA}/_fake/reset`)).status()).toBe(204);
  expect((await request.post(`${FAKE_JIRA}/_fake/sprint-scenario`)).status()).toBe(204);
  const alice = await auth(request, "alice");
  const me = await (await request.get(`${API}/v1/me`, { headers: alice })).json();
  startWorker(me.tenant_id);

  const w = await request.post(`${API}/v1/workspaces`, { headers: alice, data: { slug: `spr-${run}`, name: `Sprints ${run}` } });
  expect(w.status(), await w.text()).toBe(201);
  const created = await request.post(`${API}/v1/workspaces/${(await w.json()).id}/projects`, {
    headers: alice,
    data: { key: `S${run.toUpperCase().replace(/[^A-Z0-9]/g, "")}`.slice(0, 10), name: `Sprints ${run}`, mode: "NEW" },
  });
  expect(created.status(), await created.text()).toBe(201);
  const p = await created.json();
  const connection = await (
    await request.post(`${API}/v1/connections`, {
      headers: alice,
      data: { provider: "jira", display_name: `Jira sprints ${run}`, base_url: FAKE_JIRA, email: EMAIL, token: VALID_TOKEN },
    })
  ).json();
  const source = await request.put(`${API}/v1/projects/${p.id}/sources/jira/${connection.id}:SPR`, { headers: alice });
  expect(source.status(), await source.text()).toBe(200);
  const dave = await auth(request, "dave");
  const daveMe = await (await request.get(`${API}/v1/me`, { headers: dave })).json();
  const m = await request.put(`${API}/v1/projects/${p.id}/members/${daveMe.user_id}`, { headers: alice, data: { roles: ["developer"] } });
  expect(m.status(), await m.text()).toBe(200);

  // The first sync reads the boards and builds the issue facts.
  const listing = await poll(
    () => sprints(request, alice, p.id),
    (l) => l.boards.length === 2 && l.sources[0]?.facts_ready === true,
  );
  expect(listing.boards.map((b) => b.name)).toEqual(["SPR board", "SPR platform"]); // the kanban board has no sprints

  // 1) From the project page to the active sprint.
  const page = await signedInPage(browser, `/projects/${p.id}`, "alice");
  await page.getByTestId("sprints-link").click();
  await expect(page.getByRole("heading", { level: 1, name: "Sprints" })).toBeVisible();
  await expect(page.locator("#sprint option:checked")).toHaveText("SPR Sprint 2 — Active");
  await expect(page.getByTestId("sprint-goal")).toContainText("Ship invoicing");
  await expect(page.getByTestId("sprint-totals")).toContainText("56 issues");
  await expect(page.getByTestId("carried-over")).toContainText("1 carried over");
  const hidden = page.getByTestId("hidden-items");
  await expect(hidden).toContainText("1 issue hidden by the source's security settings");
  await expect(hidden).toContainText("1 issue in this sprint belongs to another Jira project");
  await expect(page.getByTestId("category-in_progress")).toContainText("Waiting for QA");
  await expect(page.getByTestId("category-done")).toContainText("Done");
  await expect(page.getByTestId("sprint-refresh")).toBeVisible();
  await expect(page.getByTestId("sprint-read-error")).toHaveCount(0);
  await accessible(page, "active sprint");
  await shot(page, "sprints-1-active");

  // Allocation per person: three people by name, then Unassigned last, 14 issues each.
  const people = page.getByTestId("people-table").locator("tbody th");
  await expect(people).toHaveText(["Ada Lovelace", "Lin Chen", "Sam Okafor", "Unassigned"]);
  await expect(row(page, "people-table", "Unassigned").locator("td").last()).toContainText("14");

  // Issues: 50 on the first page, 6 on the next; SPR-1 shows where it was carried over from; SPR-57 nowhere.
  await expect(table(page, "issue-table")).toHaveCount(50);
  await expect(row(page, "issue-table", "SPR-1").getByTestId("carried-from")).toHaveText("SPR Sprint 1");
  await expect(page.getByText("SPR-57")).toHaveCount(0);
  await page.getByTestId("issues-next").click();
  await expect(table(page, "issue-table")).toHaveCount(6);
  await expect(page.getByTestId("issues-next")).toHaveCount(0);
  await expect(page.getByText("SPR-57")).toHaveCount(0);
  await page.getByTestId("issues-first").click();
  await expect(table(page, "issue-table")).toHaveCount(50);

  // A count filters the issues: Unassigned in total.
  await row(page, "people-table", "Unassigned").locator("td").last().getByRole("link").click();
  await expect(page.getByTestId("active-filters")).toContainText("with no assignee");
  await expect(table(page, "issue-table")).toHaveCount(14);
  for (const cell of await table(page, "issue-table").locator("td:nth-of-type(3)").allTextContents()) expect(cell).toBe("Unassigned");
  await shot(page, "sprints-2-unassigned");
  // Lin Chen, In progress only.
  await page.getByRole("link", { name: "Clear filters" }).click();
  await row(page, "people-table", "Lin Chen").locator("td").nth(1).getByRole("link").click();
  await expect(page.getByTestId("active-filters")).toContainText("In progress issues assigned to Lin Chen");
  for (const cell of await table(page, "issue-table").locator("td:nth-of-type(3)").allTextContents()) expect(cell).toBe("Lin Chen");

  // Per team: Payments, Platform, No team (not a filter).
  await page.getByRole("link", { name: "Clear filters" }).click();
  await page.getByTestId("teams-view").click();
  await expect(page.getByTestId("team-table").locator("tbody th")).toHaveText(["Payments", "Platform", "No team"]);
  await expect(row(page, "team-table", "No team").getByRole("link")).toHaveCount(0);
  await row(page, "team-table", "Payments").locator("td").last().getByRole("link").click();
  await expect(page.getByTestId("active-filters")).toContainText("of team Payments");
  for (const cell of await table(page, "issue-table").locator("td:nth-of-type(5)").allTextContents()) expect(cell).toBe("Payments");
  await accessible(page, "team view");
  await shot(page, "sprints-3-team");

  // The future sprint, the closed one (current statuses), and the other board's.
  await page.locator("#sprint").selectOption({ label: "SPR Sprint 3 — Future" });
  await page.getByRole("button", { name: "Show" }).click();
  await expect(page.getByRole("heading", { level: 2, name: /SPR Sprint 3/ })).toBeVisible();
  await expect(table(page, "issue-table")).toHaveCount(3);
  await expect(page.getByTestId("hidden-items")).toHaveCount(0);
  await page.locator("#sprint").selectOption({ label: "SPR Sprint 1 — Closed" });
  await page.getByRole("button", { name: "Show" }).click();
  await expect(page.getByRole("heading", { level: 2, name: /SPR Sprint 1/ })).toBeVisible();
  await expect(page.getByTestId("sprint-summary")).toContainText("completed");
  await expect(page.getByTestId("sprint-totals")).toContainText("4 issues");
  await expect(page.getByTestId("carried-over")).toHaveCount(0);
  await accessible(page, "closed sprint");
  await shot(page, "sprints-4-closed");
  await page.locator("#sprint").selectOption({ label: "Platform 1 — Active" });
  await page.getByRole("button", { name: "Show" }).click();
  await expect(page.getByRole("heading", { level: 2, name: /Platform 1/ })).toBeVisible();
  await expect(table(page, "issue-table")).toHaveCount(1);
  await expect(row(page, "issue-table", "SPR-64")).toContainText("Lin Chen");

  // 2) Jira refuses the sprint read: Refresh queues a sync; the board keeps the last sprints and says so.
  const fault = await request.post(`${FAKE_JIRA}/_fake/agile-fault`, { data: { path: "/rest/agile/1.0/board", mode: "403" } });
  expect(fault.status()).toBe(204);
  await page.goto(`/projects/${p.id}/sprints`);
  await page.getByTestId("sprint-refresh").getByRole("button", { name: "Refresh now" }).click();
  await expect(page.getByTestId("sprint-refresh-success")).toContainText("queued");
  await poll(
    () => sprints(request, alice, p.id),
    (l) => l.sources[0].sprint_read.error !== null,
  );
  await page.reload();
  await expect(page.getByTestId("sprint-read-error")).toContainText("The last sprint read failed: Not found or no access");
  await expect(page.getByTestId("sprint-read-error")).toContainText("last successful read");
  await expect(page.getByTestId("issues-read-at")).not.toContainText("never");
  await expect(page.locator("#sprint option:checked")).toHaveText("SPR Sprint 2 — Active");
  await expect(table(page, "issue-table")).toHaveCount(50);
  await accessible(page, "failed read");
  await shot(page, "sprints-5-read-failed");

  // 3) A developer reads, with no Refresh, and the secured issue appears nowhere.
  const devPage = await signedInPage(browser, `/projects/${p.id}/sprints`, "dave");
  await expect(devPage.getByTestId("sprint-totals")).toContainText("56 issues");
  await expect(devPage.getByTestId("sprint-refresh")).toHaveCount(0);
  await expect(devPage.getByTestId("hidden-items")).toContainText("1 issue hidden");
  await expect(devPage.getByText("SPR-57")).toHaveCount(0);
  await expect(devPage.getByText("Staff only")).toHaveCount(0);
  await accessible(devPage, "developer");
  await shot(devPage, "sprints-6-developer");

  expect((await request.post(`${FAKE_JIRA}/_fake/reset`)).status()).toBe(204);
});
