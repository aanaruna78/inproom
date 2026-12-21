import { expect, test, type APIRequestContext, type Page } from "@playwright/test";

const API = "http://localhost:8000";
const SHOTS = process.env.E2E_SCREENSHOT_DIR;
async function setup(request: APIRequestContext, tag: string) {
  const token = await request.post("http://localhost:18080/realms/inproom/protocol/openid-connect/token", {
    form: { grant_type: "password", client_id: "inproom-dev-cli", username: "alice", password: "alice-local" },
  });
  const headers = { Authorization: `Bearer ${(await token.json()).access_token}` };
  const slug = `qa97-${tag}-${Date.now().toString(36)}`;
  const wr = await request.post(`${API}/v1/workspaces`, { headers, data: { slug, name: slug } });
  expect(wr.status(), await wr.text()).toBe(201);
  const pr = await request.post(`${API}/v1/workspaces/${(await wr.json()).id}/projects`, {
    headers, data: { key: `Q${Date.now().toString(36).toUpperCase()}`.slice(0, 10), name: slug, mode: "NEW" },
  });
  expect(pr.status(), await pr.text()).toBe(201);
  const id = (await pr.json()).id;
  const base = `${API}/v1/projects/${id}/breakdown`;
  const add = async (kind: string, title: string, parent_id?: string) => {
    const r = await request.post(`${base}/nodes`, { headers, data: { kind, title, ...(parent_id ? { parent_id } : {}) } });
    expect(r.status(), await r.text()).toBe(201);
    return r.json();
  };
  return { id, base, headers, add };
}
async function login(page: Page, id: string) {
  await page.goto(`/projects/${id}/breakdown`);
  await page.locator("#username").fill("alice");
  await page.locator("#password").fill("alice-local");
  await page.locator("#kc-login").click();
  await expect(page.getByTestId("signed-in-user")).toBeVisible();
}
async function shot(page: Page, name: string) {
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true });
}

test("QA: restore selection of a Story and the Subtask removed with it succeeds", async ({ page, request }) => {
  test.fail(true, "INPROOM-349: fixed in its own commit");
  const e = await setup(request, "restore");
  const epic = await e.add("epic", "Accounts");
  const story = await e.add("story", "Register", epic.id);
  const task = await e.add("subtask", "Email check", story.id);
  const r = await request.post(`${e.base}/nodes/${story.id}/remove`, {
    headers: { ...e.headers, "If-Match": `"${story.version}"` }, data: { below: [task.id], reason: "QA archive" },
  });
  expect(r.status(), await r.text()).toBe(200);
  await login(page, e.id);
  const list = page.getByTestId("removed-list");
  await expect(list.getByTestId("removed-item")).toHaveCount(2);
  for (const box of await list.getByRole("checkbox").all()) await box.check();
  await list.getByRole("button", { name: "Restore the selected" }).click();
  await expect(list.locator('[role="status"], [role="alert"]')).toBeVisible();
  const state = await (await request.get(e.base, { headers: e.headers })).json();
  console.log("QA_RESTORE_GROUP", JSON.stringify({ project: e.id, message: await list.innerText(), titles: state.nodes.map((n: { title: string }) => n.title) }));
  await shot(page, "qa97-restore-group-selection");
  expect(state.nodes.map((n: { title: string }) => n.title)).toEqual(["Accounts", "Register", "Email check"]);
});

test("QA: all 205 Stories under one Epic remain reachable when opened", async ({ page, request }) => {
  test.fail(true, "INPROOM-350: fixed in its own commit");
  test.setTimeout(180_000);
  const e = await setup(request, "wide");
  const epic = await e.add("epic", "Wide Epic");
  for (let i = 0; i < 205; i++) await e.add("story", `Story ${String(i).padStart(3, "0")}`, epic.id);
  const api = await (await request.get(`${e.base}/nodes?parent=${epic.id}&limit=200`, { headers: e.headers })).json();
  expect(api.items).toHaveLength(200);
  expect(api.next_cursor).toBeTruthy();
  await login(page, e.id);
  await expect(page.getByTestId("lazy")).toContainText("206 items");
  await page.getByTestId("toggle").click();
  await expect(page.locator('[data-testid="node"][data-kind="story"]')).toHaveCount(200);
  // Any supplied continuation control is followed; the initial implementation has none for children.
  const more = page.getByRole("link", { name: /next stories|more stories|load more|next children/i }).or(page.getByRole("button", { name: /next stories|more stories|load more|next children/i }));
  if (await more.count()) await more.first().click();
  const visible = await page.locator('[data-testid="node"][data-kind="story"]').count();
  console.log("QA_CHILD_PAGING", JSON.stringify({ project: e.id, api_total: 205, shown: visible, api_has_next: !!api.next_cursor, continuation_controls: await more.count() }));
  await shot(page, "qa97-child-page-truncated");
  await expect(page.getByTestId("node-link").filter({ hasText: "Story 204" })).toBeVisible();
});

test("QA: the 51st removed item remains available for restore", async ({ page, request }) => {
  test.fail(true, "INPROOM-350: fixed in its own commit");
  test.setTimeout(120_000);
  const e = await setup(request, "removed");
  const items = [];
  for (let i = 0; i < 51; i++) items.push(await e.add("epic", `Archived ${String(i).padStart(2, "0")}`));
  const r = await request.post(`${e.base}/batch`, {
    headers: { ...e.headers, "Idempotency-Key": crypto.randomUUID() },
    data: { operations: items.map((n) => ({ op: "remove", node_id: n.id, version: n.version, below: [] })) },
  });
  expect(r.status(), await r.text()).toBe(200);
  const api = await (await request.get(`${e.base}/nodes?removed=true&limit=50`, { headers: e.headers })).json();
  expect(api.items).toHaveLength(50);
  expect(api.next_cursor).toBeTruthy();
  await login(page, e.id);
  const list = page.getByTestId("removed-list");
  const shown = await list.getByTestId("removed-item").count();
  console.log("QA_REMOVED_PAGING", JSON.stringify({ project: e.id, api_total: 51, shown, api_has_next: !!api.next_cursor, links: await list.getByRole("link").allTextContents() }));
  await shot(page, "qa97-removed-page-truncated");
  // No continuation is currently rendered, so the invariant fails on 50 shown / 51 stored.
  expect(shown).toBe(51);
});

test("QA: reorder and copy work through the page", async ({ page, request }) => {
  const e = await setup(request, "copy");
  const a = await e.add("epic", "First Epic");
  await e.add("epic", "Second Epic");
  await e.add("story", "Original Story", a.id);
  await login(page, e.id);
  await page.getByTestId("node-link").filter({ hasText: "Epic Second Epic" }).click();
  await page.getByTestId("move-up").getByRole("button", { name: "Move up" }).click();
  // The move-up form disappears when this item becomes first; verify persisted order.
  await expect.poll(async () => {
    const current = await (await request.get(e.base, { headers: e.headers })).json();
    return current.nodes.filter((n: { kind: string }) => n.kind === "epic")[0].title;
  }).toBe("Second Epic");
  await page.reload();
  let state = await (await request.get(e.base, { headers: e.headers })).json();
  expect(state.nodes.filter((n: { kind: string }) => n.kind === "epic").map((n: { title: string }) => n.title)).toEqual(["Second Epic", "First Epic"]);
  await page.getByTestId("node-link").filter({ hasText: "Epic First Epic" }).first().click();
  await expect(page).toHaveURL(new RegExp(`node=${a.id}`)); // wait for the navigation, or the old page's Copy form is used
  const copy = page.getByTestId("copy");
  await copy.getByLabel("With everything below it").check();
  await copy.getByRole("button", { name: "Copy this Epic" }).click();
  await expect(page.getByTestId("copied")).toBeVisible();
  state = await (await request.get(e.base, { headers: e.headers })).json();
  expect(state.nodes).toHaveLength(5);
  expect(state.nodes.filter((n: { title: string }) => n.title === "Original Story")).toHaveLength(2);
  await shot(page, "qa97-copy-and-reorder");
});
