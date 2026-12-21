import AxeBuilder from "@axe-core/playwright";
import { expect, test, type APIRequestContext, type Browser, type Page } from "@playwright/test";

/**
 * INPROOM-348 / story INPROOM-97: a person builds and changes the Epic → Story → Subtask tree by hand, against the
 * real API and database. No model and no Jira are needed: nothing here writes to Jira.
 * 1) A one-line Epic, a Story and a Subtask by hand; the Story's title is edited; the Story moves to another
 *    Epic with its Subtask; the tree reads the same after a reload.
 * 2) Two people edit the same Story: the second sees what the first changed and applies theirs on top.
 * 3) The Story is removed with its Subtask and restored from "Removed items"; two Stories move together.
 * 4) A tree of 1,530 items opens with its 30 Epics only, opens one Epic on demand, and finds a Subtask by name.
 * Axe at each state; screenshots.
 */

const SHOTS = process.env.E2E_SCREENSHOT_DIR;
const API = "http://localhost:8000";
const TOKEN_URL = "http://localhost:18080/realms/inproom/protocol/openid-connect/token";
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

const run = Date.now().toString(36).slice(-5);

async function project(request: APIRequestContext, alice: H, tag: string) {
  const w = await request.post(`${API}/v1/workspaces`, { headers: alice, data: { slug: `bh${tag.toLowerCase()}-${run}`, name: `Hierarchy ${tag} ${run}` } });
  expect(w.status(), await w.text()).toBe(201);
  const created = await request.post(`${API}/v1/workspaces/${(await w.json()).id}/projects`, {
    headers: alice,
    data: { key: `H${tag}${run.toUpperCase().replace(/[^A-Z0-9]/g, "")}`.slice(0, 10), name: `Hierarchy ${tag} ${run}`, mode: "NEW" },
  });
  expect(created.status(), await created.text()).toBe(201);
  return created.json();
}

const panel = (page: Page) => page.getByTestId("node-panel");
const nodeRow = (page: Page, title: string) => page.getByTestId("node").filter({ has: page.getByTestId("node-link").filter({ hasText: title }) }).last();

async function open(page: Page, title: string) {
  await page.getByTestId("node-link").filter({ hasText: title }).first().click();
  await expect(page.locator("#node")).toContainText(title);
}

async function add(page: Page, form: string, label: string, title: string) {
  const f = page.getByTestId(form);
  await f.getByLabel(label).fill(title);
  await f.getByRole("button").last().click();
  await expect(page.getByTestId("node-link").filter({ hasText: title }).first()).toBeVisible();
}

test("build a tree by hand, move, edit together, remove and restore, and move two at once", async ({ browser, request }) => {
  test.setTimeout(240_000);
  const alice = await auth(request, "alice");
  const p = await project(request, alice, "A");
  const page = await signedInPage(browser, `/projects/${p.id}/breakdown`, "alice");

  // 1) one line each, by hand; edit; move with what is below
  await add(page, "add-epic", "Epic title", "Accounts");
  await open(page, "Accounts");
  await add(page, "add-child", "Story title", "Sign up");
  await open(page, "Sign up");
  await add(page, "add-child", "Subtask title", "Email check");
  await add(page, "add-epic", "Epic title", "Administration");
  await open(page, "Sign up");
  const edit = panel(page).getByTestId("edit-node");
  await edit.getByLabel("Title").fill("Sign up with email");
  await edit.getByRole("button", { name: "Save" }).click();
  await expect(edit.getByTestId("edit-node-success")).toBeVisible();
  const move = panel(page).getByTestId("move-to");
  await move.getByLabel("New Epic").selectOption({ label: "Administration" });
  await move.getByRole("button", { name: "Move this Story" }).click();
  await expect(move.getByTestId("move-to-success")).toContainText("Moved, with everything below it");
  await page.reload();
  const admin = nodeRow(page, "Administration");
  await expect(admin.getByTestId("node-link")).toHaveText(["Epic Administration", "Story Sign up with email", "Subtask Email check"]);
  await expect(nodeRow(page, "Accounts").getByTestId("node-link")).toHaveText(["Epic Accounts"]);
  await accessible(page, "moved");
  await shot(page, "hierarchy-1-moved");

  // 2) someone else saves first: the panel shows their change, and mine goes on top
  const story = page.url();
  const other = await signedInPage(browser, story, "alice");
  const theirs = panel(other).getByTestId("edit-node");
  await theirs.getByLabel("Title").fill("Sign up by email");
  await theirs.getByRole("button", { name: "Save" }).click();
  await expect(theirs.getByTestId("edit-node-success")).toBeVisible();
  const mine = panel(page).getByTestId("edit-node");
  await mine.getByLabel("Goal", { exact: true }).fill("New people get an account in a minute.");
  await mine.getByRole("button", { name: "Save" }).click();
  const conflict = mine.getByTestId("conflict");
  await expect(conflict).toBeVisible();
  await expect(conflict.locator('tr[data-field="title"]')).toContainText("Sign up with email");
  await expect(conflict.locator('tr[data-field="title"]')).toContainText("Sign up by email");
  await expect(mine.locator(`textarea[name="field:goal"]`)).toHaveValue("New people get an account in a minute.");
  await accessible(page, "conflict");
  await shot(page, "hierarchy-2-conflict");
  await conflict.getByTestId("apply-on-top").click();
  await expect(mine.getByTestId("edit-node-success")).toBeVisible();
  await page.reload();
  await expect(page.locator("#node")).toContainText("Sign up by email");
  await expect(panel(page).getByTestId("node-fields")).toContainText("New people get an account in a minute.");

  // 3) remove with what is below, then restore from the list
  await panel(page).getByTestId("remove-node").getByRole("button", { name: "Remove 2 items" }).click();
  await expect(page.getByTestId("removed")).toContainText("2 items were removed");
  const removedList = page.getByTestId("removed-list");
  await expect(removedList.getByTestId("removed-item")).toHaveCount(2);
  await accessible(page, "removed");
  await shot(page, "hierarchy-3-removed");
  await removedList.getByTestId("removed-item").filter({ hasText: "Sign up by email", hasNotText: "Email check" }).getByRole("checkbox").check();
  await removedList.getByRole("button", { name: "Restore the selected" }).click();
  await expect(removedList.getByTestId("restore-success").or(page.getByText("2 items are back in the tree"))).toBeVisible();
  await expect(nodeRow(page, "Administration").getByTestId("node-link")).toHaveText(["Epic Administration", "Story Sign up by email", "Subtask Email check"]);
  // two Stories move to Accounts together
  await open(page, "Administration");
  await add(page, "add-child", "Story title", "Roles");
  await nodeRow(page, "Roles").getByTestId("pick").first().check();
  await nodeRow(page, "Sign up by email").getByTestId("pick").first().check();
  const bulk = page.getByTestId("bulk-change");
  await bulk.getByLabel("Change").selectOption("move");
  await bulk.getByLabel("New parent (for a move)").selectOption({ label: "Epic: Accounts" });
  await bulk.getByRole("button", { name: "Apply to the selected" }).click();
  await expect(bulk.getByTestId("bulk-change-success")).toContainText("2 moved");
  await expect(nodeRow(page, "Accounts").getByTestId("node-link")).toHaveText(["Epic Accounts", "Story Sign up by email", "Subtask Email check", "Story Roles"]);
  await accessible(page, "bulk");
  await shot(page, "hierarchy-4-bulk");
});

test("a tree of 1,530 items opens with its Epics and finds a Subtask by name", async ({ browser, request }) => {
  test.setTimeout(420_000);
  const alice = await auth(request, "alice");
  const p = await project(request, alice, "B");
  const nodes = `${API}/v1/projects/${p.id}/breakdown/nodes`;
  const post = async (data: object) => {
    const r = await request.post(nodes, { headers: alice, data });
    expect(r.status(), await r.text()).toBe(201);
    return (await r.json()).id as string;
  };
  for (let a = 0; a < 30; a++) {
    const epic = await post({ kind: "epic", title: `Epic ${a}` });
    for (let b = 0; b < 10; b++) {
      const story = await post({ kind: "story", title: `Story ${a}-${b}`, parent_id: epic });
      await Promise.all([0, 1, 2, 3].map((c) => post({ kind: "subtask", title: `Task ${a}-${b}-${c}`, parent_id: story })));
    }
  }
  const page = await signedInPage(browser, `/projects/${p.id}/breakdown`, "alice");
  const start = Date.now();
  await page.goto(`/projects/${p.id}/breakdown`);
  await expect(page.getByTestId("lazy")).toContainText("1530 items");
  const firstLoad = Date.now() - start;
  await expect(page.getByTestId("node")).toHaveCount(30);
  await nodeRow(page, "Epic 17").getByTestId("toggle").click();
  await expect(nodeRow(page, "Epic 17").getByTestId("node")).toHaveCount(10);
  await expect(page.getByTestId("node")).toHaveCount(40);
  await accessible(page, "large tree");
  await shot(page, "hierarchy-5-large");
  await page.getByRole("search").getByLabel("Find an item").fill("Task 29-9");
  await page.getByRole("search").getByRole("button", { name: "Find" }).click();
  const hits = page.getByTestId("search-hit");
  await expect(hits).toHaveCount(4);
  await expect(hits.first()).toContainText("in Epic 29 › Story 29-9");
  await accessible(page, "search");
  await shot(page, "hierarchy-6-search");
  console.log(`first load of 1,530 items: ${firstLoad} ms`);
  expect(firstLoad).toBeLessThan(10_000);
});

test("a Story and a Subtask removed before it come back together when both are ticked", async ({ browser, request }) => {
  // INPROOM-349: one restore per removal, parents first (the Subtask's own restore needs its Story back)
  const alice = await auth(request, "alice");
  const p = await project(request, alice, "R");
  const base = `${API}/v1/projects/${p.id}/breakdown`;
  const post = async (data: object) => {
    const r = await request.post(`${base}/nodes`, { headers: alice, data });
    expect(r.status(), await r.text()).toBe(201);
    return r.json();
  };
  const remove = async (n: { id: string; version: number }, below: string[]) => {
    const r = await request.post(`${base}/nodes/${n.id}/remove`, { headers: { ...alice, "If-Match": `"${n.version}"` }, data: { below, reason: "not now" } });
    expect(r.status(), await r.text()).toBe(200);
  };
  const epic = await post({ kind: "epic", title: "Accounts" });
  const story = await post({ kind: "story", title: "Register", parent_id: epic.id });
  const first = await post({ kind: "subtask", title: "Email check", parent_id: story.id });
  const second = await post({ kind: "subtask", title: "Password rules", parent_id: story.id });
  await remove(first, []); // removed on its own, before its Story
  await remove(story, [second.id]); // the Story with the Subtask still under it
  const page = await signedInPage(browser, `/projects/${p.id}/breakdown`, "alice");
  const list = page.getByTestId("removed-list");
  await expect(list.getByTestId("removed-item")).toHaveCount(3);
  const item = list.getByTestId("removed-item");
  await item.filter({ hasText: "Register" }).filter({ hasNotText: "Email check" }).filter({ hasNotText: "Password rules" }).getByRole("checkbox").check();
  await item.filter({ hasText: "Email check" }).getByRole("checkbox").check();
  await list.getByRole("button", { name: "Restore the selected" }).click();
  await expect(page.getByText("3 items are back in the tree")).toBeVisible(); // Password rules came back with its Story
  const tree = await (await request.get(base, { headers: alice })).json();
  expect(tree.nodes.map((n: { title: string }) => n.title).sort()).toEqual(["Accounts", "Email check", "Password rules", "Register"]);
  await expect(list).toContainText("Nothing has been removed.");
  await accessible(page, "restored from two removals");
});

test("every removed item and every search hit is reachable past the first page", async ({ browser, request }) => {
  // INPROOM-350: the page follows the API's next pages instead of dropping them
  test.setTimeout(180_000);
  const alice = await auth(request, "alice");
  const p = await project(request, alice, "P");
  const base = `${API}/v1/projects/${p.id}/breakdown`;
  const post = async (title: string) => {
    const r = await request.post(`${base}/nodes`, { headers: alice, data: { kind: "epic", title } });
    expect(r.status(), await r.text()).toBe(201);
    return r.json();
  };
  const old = [];
  for (let i = 0; i < 101; i++) old.push(await post(`Old ${String(i).padStart(3, "0")}`));
  for (let i = 0; i < 55; i++) await post(`Live ${String(i).padStart(2, "0")}`);
  const r = await request.post(`${base}/batch`, {
    headers: { ...alice, "Idempotency-Key": crypto.randomUUID() },
    data: { operations: old.map((n) => ({ op: "remove", node_id: n.id, version: n.version, below: [] })) },
  });
  expect(r.status(), await r.text()).toBe(200);
  const page = await signedInPage(browser, `/projects/${p.id}/breakdown`, "alice");
  const list = page.getByTestId("removed-list");
  await expect(list.getByTestId("removed-item")).toHaveCount(100);
  await list.getByRole("link", { name: "Next removed items" }).click();
  await expect(list.getByTestId("removed-item")).toHaveCount(1);
  await list.getByTestId("removed-item").getByRole("checkbox").check();
  await list.getByRole("button", { name: "Restore the selected" }).click();
  await expect(page.getByText("1 item is back in the tree")).toBeVisible();
  await accessible(page, "removed items, second page");
  await page.getByRole("link", { name: "First removed items" }).click();
  await expect(list.getByTestId("removed-item")).toHaveCount(100);
  await page.getByRole("search").getByLabel("Find an item").fill("Live");
  await page.getByRole("search").getByRole("button", { name: "Find" }).click();
  await expect(page.getByTestId("search-hit")).toHaveCount(50);
  await page.getByTestId("search-results").getByRole("link", { name: "Next results" }).click();
  await expect(page.getByTestId("search-hit")).toHaveCount(5);
  await expect(page.getByTestId("search-results")).toContainText("Live 54");
  await accessible(page, "search, second page");
  await shot(page, "hierarchy-7-pages");
});
