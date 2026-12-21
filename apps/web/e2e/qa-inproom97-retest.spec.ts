import { execFileSync } from "node:child_process";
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

test("QA retest: restore selections from legacy removals without removal_id", async ({ page, request }) => {
  const e = await setup(request, "legacy");
  const epic = await e.add("epic", "Accounts");
  const story = await e.add("story", "Register", epic.id);
  const early = await e.add("subtask", "Earlier removal", story.id);
  const together = await e.add("subtask", "With the Story", story.id);
  for (const [n, below] of [[early, []], [story, [together.id]]] as const) {
    const r = await request.post(`${e.base}/nodes/${n.id}/remove`, {
      headers: { ...e.headers, "If-Match": `"${n.version}"` }, data: { below, reason: "QA legacy fixture" },
    });
    expect(r.status(), await r.text()).toBe(200);
  }
  // Simulate rows removed before0055 in the dedicated local QA database, scoped to this new project.
  execFileSync("uv", ["run", "python", "-c", `
import os, sys
from sqlalchemy import create_engine, text
with create_engine(os.environ['INPROOM_DATABASE_URL']).begin() as c:
    c.execute(text('UPDATE breakdown_nodes SET removal_id=NULL WHERE project_id=CAST(:p AS uuid)'), {'p': sys.argv[1]})
`, e.id], { cwd: "../api", env: process.env });
  const rows = await (await request.get(`${e.base}/nodes?removed=true`, { headers: e.headers })).json();
  expect(rows.items).toHaveLength(3);
  expect(rows.items.every((r: { removal_id: string | null }) => r.removal_id === null)).toBe(true);
  await login(page, e.id);
  const list = page.getByTestId("removed-list");
  for (const box of await list.getByRole("checkbox").all()) await box.check();
  await list.getByRole("button", { name: "Restore the selected" }).click();
  await expect(page.getByText("3 items are back in the tree")).toBeVisible();
  const tree = await (await request.get(e.base, { headers: e.headers })).json();
  expect(tree.nodes.map((n: { title: string }) => n.title).sort()).toEqual(["Accounts", "Earlier removal", "Register", "With the Story"]);
  await expect(list.getByTestId("removed-item")).toHaveCount(0);
  await shot(page, "qa97-retest-legacy-restore");
});

test("QA retest: parent choices, siblings and descendants work beyond500 rows", async ({ page, request }) => {
  test.setTimeout(240_000);
  const e = await setup(request, "over500");
  const epic = await e.add("epic", "Wide Epic");
  const stories: { id: string }[] = [];
  for (let i = 0; i < 501; i++) stories.push(await e.add("story", `Story ${String(i).padStart(3, "0")}`, epic.id));
  const task = await e.add("subtask", "Move this task", stories[0].id);
  await login(page, e.id);
  await page.goto(`/projects/${e.id}/breakdown?node=${epic.id}`);
  await expect(page.getByTestId("remove-below").getByRole("listitem")).toHaveCount(502);
  await expect(page.getByTestId("remove-node").getByRole("button", { name: "Remove 503 items" })).toBeVisible();
  await page.goto(`/projects/${e.id}/breakdown?node=${stories[500].id}`);
  await page.getByTestId("move-up").getByRole("button", { name: "Move up" }).click();
  await expect.poll(async () => {
    const tree = await (await request.get(e.base, { headers: e.headers })).json();
    return tree.nodes.find((n: { id: string }) => n.id === stories[500].id).position;
  }).toBe(499);
  await page.goto(`/projects/${e.id}/breakdown?node=${task.id}`);
  const move = page.getByTestId("move-to");
  await expect(move.getByLabel("New Story").locator("option")).toHaveCount(501);
  await move.getByLabel("New Story").selectOption(stories[500].id);
  await move.getByRole("button", { name: "Move this Subtask" }).click();
  await expect.poll(async () => {
    const n = await (await request.get(`${e.base}/nodes/${task.id}`, { headers: e.headers })).json();
    return n.parent_id;
  }).toBe(stories[500].id);
  console.log("QA_OVER500", JSON.stringify({ project: e.id, descendants: 502, parent_choices: 501, moved_story_position: 499, task_parent: stories[500].id }));
  await shot(page, "qa97-retest-over500");
});

