import AxeBuilder from "@axe-core/playwright";
import { expect, test, type APIRequestContext, type Browser, type Page } from "@playwright/test";

/**
 * INPROOM-326 / story INPROOM-48: the breakdown review against the real API and database; Jira is the fake on
 * :18091 (project LEG). No model is needed: the tree is written by hand.
 * 1) A developer submits; the counts and the exact Jira bodies show; the Breakdown page is locked.
 * 2) A product owner requests changes with an item comment; the tree unlocks; the developer edits one Story and
 *    resubmits; submission 2's diff shows only that Story.
 * 3) The developer cannot decide; the product owner accepts submission 2: approved.
 * 4) An edit after approval shows the approval as stale, with the reason.
 * 5) A viewer sees everything and no decision forms.
 * 6) Nothing reached Jira but reads.
 * Axe on every screen; screenshots.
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

const run = Date.now().toString(36).slice(-5);

async function member(request: APIRequestContext, alice: Record<string, string>, projectId: string, username: string, role: string) {
  const me = await (await request.get(`${API}/v1/me`, { headers: await auth(request, username) })).json();
  const r = await request.put(`${API}/v1/projects/${projectId}/members/${me.user_id}`, { headers: alice, data: { roles: [role] } });
  expect(r.status(), await r.text()).toBe(200);
  return me.user_id as string;
}

async function node(request: APIRequestContext, alice: Record<string, string>, projectId: string, kind: string, title: string, parent?: string) {
  const r = await request.post(`${API}/v1/projects/${projectId}/breakdown/nodes`, {
    headers: { ...alice, "Idempotency-Key": crypto.randomUUID() },
    data: { kind, title, ...(parent ? { parent_id: parent } : {}) },
  });
  expect(r.status(), await r.text()).toBe(201);
  return r.json();
}

/** Opens a node on the Breakdown page and renames it. */
async function rename(page: Page, from: string, to: string) {
  await page.getByTestId("node-link").filter({ hasText: from }).first().click();
  const panel = page.getByTestId("node-panel");
  await expect(panel.locator("#node")).toContainText(from);
  const edit = panel.getByTestId("edit-node");
  await edit.getByLabel("Title", { exact: true }).fill(to);
  await edit.getByRole("button", { name: "Save" }).click();
  await expect(edit.getByTestId("edit-node-success")).toBeVisible();
}

test("submit, request changes, resubmit, accept; stale after an edit; a viewer reads", async ({ browser, request }) => {
  test.setTimeout(300_000);
  expect((await request.post(`${FAKE_JIRA}/_fake/reset`)).status()).toBe(204);
  const alice = await auth(request, "alice");
  const w = await request.post(`${API}/v1/workspaces`, { headers: alice, data: { slug: `rv-${run}`, name: `Review ${run}` } });
  expect(w.status(), await w.text()).toBe(201);
  const created = await request.post(`${API}/v1/workspaces/${(await w.json()).id}/projects`, {
    headers: alice,
    data: { key: `RV${run.toUpperCase().replace(/[^A-Z0-9]/g, "")}`.slice(0, 10), name: `Review ${run}`, mode: "NEW" },
  });
  expect(created.status(), await created.text()).toBe(201);
  const p = await created.json();
  const connection = await (
    await request.post(`${API}/v1/connections`, {
      headers: alice,
      data: { provider: "jira", display_name: `Jira review ${run}`, base_url: FAKE_JIRA, email: EMAIL, token: VALID_TOKEN },
    })
  ).json();
  const source = await request.put(`${API}/v1/projects/${p.id}/sources/jira/${connection.id}:LEG`, { headers: alice });
  expect(source.status(), await source.text()).toBe(200);
  const settings = await (await request.get(`${API}/v1/projects/${p.id}/settings`, { headers: alice })).json();
  const mode = await request.put(`${API}/v1/projects/${p.id}/settings`, {
    headers: { ...alice, "If-Match": `"${settings.version}"` },
    data: { settings: { write_mode: "draft_only" } },
  });
  expect(mode.status(), await mode.text()).toBe(200);
  await member(request, alice, p.id, "dave", "developer");
  const erinId = await member(request, alice, p.id, "erin", "product_owner");
  const epic = await node(request, alice, p.id, "epic", "Sign-in");
  const story = await node(request, alice, p.id, "story", "SSO", epic.id);
  await node(request, alice, p.id, "subtask", "Callback", story.id);
  const plan = await (await request.get(`${API}/v1/projects/${p.id}/breakdown/plan`, { headers: alice })).json();
  expect(plan.ready, JSON.stringify(plan.blockers.concat(plan.items.flatMap((i: { blockers: unknown[] }) => i.blockers)))).toBe(true);
  const jiraBefore = (await (await request.get(`${FAKE_JIRA}/_fake/calls`)).json().catch(() => [])) as unknown[];
  const reviewUrl = `/projects/${p.id}/breakdown/review`;

  // 1) The developer submits: the exact Jira bodies and counts; the Breakdown page is locked.
  const dave = await signedInPage(browser, `/projects/${p.id}/breakdown`, "dave");
  await dave.getByTestId("to-review").getByRole("link").click();
  await expect(dave.getByRole("heading", { level: 1 })).toHaveText("Breakdown review");
  await accessible(dave, "nothing submitted");
  await shot(dave, "review-1-empty");
  await dave.getByTestId("submit-review").getByRole("button", { name: "Submit for approval" }).click();
  await expect(dave.getByTestId("submit-review-success")).toContainText("Submitted as submission 1");
  await expect(dave.getByTestId("payload-item")).toHaveCount(3);
  await expect(dave.getByTestId("review-counts")).toContainText("3 to create");
  const storyRow = dave.getByTestId("payload-item").filter({ hasText: "SSO" });
  await storyRow.locator("summary").click();
  await expect(storyRow.getByTestId("payload-create")).toContainText("summary");
  await expect(storyRow.getByTestId("payload-create")).toContainText("LEG");
  await expect(dave.getByTestId("decide-why")).toContainText("Only project admins and product owners decide.");
  await accessible(dave, "submitted");
  await shot(dave, "review-2-submitted");
  await dave.goto(`/projects/${p.id}/breakdown`);
  await expect(dave.getByTestId("locked-banner")).toContainText("submission 1 is in review");
  await expect(dave.getByTestId("add-epic")).toHaveCount(0);
  await accessible(dave, "locked breakdown");
  await shot(dave, "review-3-locked");

  // 2) The product owner requests changes with a comment on the Story.
  const erin = await signedInPage(browser, reviewUrl, "erin");
  const changes = erin.getByTestId("request-changes");
  await changes.getByLabel("What needs to change (required)").fill("Name the identity provider");
  await changes.getByText("Comment on items (optional)").click();
  await changes.getByLabel(/^Story .*: SSO$/).fill("Which IdP?");
  await accessible(erin, "decision forms");
  await shot(erin, "review-4-decide");
  await changes.getByRole("button", { name: "Request changes" }).click();
  await expect(erin.getByTestId("decide-why")).toContainText("Changes were requested");
  await expect(erin.getByTestId("comment")).toContainText("Which IdP?");
  await expect(erin.getByTestId("history-version")).toHaveAttribute("data-status", "rejected");

  // The developer edits one Story and resubmits: submission 2 shows only that Story as changed.
  await dave.goto(`/projects/${p.id}/breakdown`);
  await expect(dave.getByTestId("locked-banner")).toHaveCount(0);
  await rename(dave, "SSO", "SSO with Okta");
  await dave.goto(reviewUrl);
  await dave.getByTestId("submit-review").getByRole("button", { name: "Submit for approval" }).click();
  await expect(dave.getByTestId("submit-review-success")).toContainText("Submitted as submission 2");
  await expect(dave.getByTestId("diff-previous-counts")).toHaveText("1 changed · 2 unchanged");
  const changed = dave.getByTestId("diff-previous").getByTestId("diff-item");
  await expect(changed).toHaveCount(1);
  await expect(changed).toContainText("SSO with Okta");
  await expect(changed.locator('[data-field="fields.summary"]')).toContainText("SSO → SSO with Okta");
  await accessible(dave, "resubmitted");
  await shot(dave, "review-5-resubmitted");

  // 3) The product owner accepts submission 2.
  await erin.reload();
  const accept = erin.getByTestId("accept");
  await expect(accept.getByRole("button", { name: "Accept submission 2" })).toBeVisible();
  await accept.getByRole("button", { name: "Accept submission 2" }).click();
  await expect(erin.getByTestId("decide-why")).toContainText("Approved.");
  await expect(erin.getByTestId("review-status")).toHaveAttribute("data-status", "approved");
  await expect(erin.getByTestId("history-version")).toHaveCount(2);
  await expect(erin.getByTestId("history-version").nth(0)).toHaveAttribute("data-status", "rejected");
  await expect(erin.getByTestId("history-version").nth(1)).toHaveAttribute("data-status", "approved");
  await accessible(erin, "approved");
  await shot(erin, "review-6-approved");

  // 4) An edit after approval: the approval is stale, with the reason.
  await dave.goto(`/projects/${p.id}/breakdown`);
  await rename(dave, "Sign-in", "Sign-in and sessions");
  await dave.goto(reviewUrl);
  await expect(dave.getByTestId("review-status")).toHaveAttribute("data-status", "stale");
  await expect(dave.getByTestId("review-reasons")).toContainText("approval stale: the tree changed");
  await accessible(dave, "stale");
  await shot(dave, "review-7-stale");

  // 5) A viewer reads everything and sees no decision forms.
  const r = await request.put(`${API}/v1/projects/${p.id}/members/${erinId}`, { headers: alice, data: { roles: ["viewer"] } });
  expect(r.status()).toBe(200);
  await erin.reload();
  await expect(erin.getByTestId("payload-item")).toHaveCount(3);
  await expect(erin.getByTestId("decide-why")).toBeVisible();
  await expect(erin.getByTestId("accept")).toHaveCount(0);
  await expect(erin.getByTestId("request-changes")).toHaveCount(0);
  await expect(erin.getByTestId("submit-review")).toHaveCount(0);
  await accessible(erin, "viewer");
  await shot(erin, "review-8-viewer");

  // Keyboard: the version history links are reachable and work without a mouse.
  await erin.getByTestId("history-version").nth(0).getByRole("link").focus();
  await erin.keyboard.press("Enter");
  await expect(erin.locator("#version")).toContainText("Submission 1");

  // 6) Nothing reached Jira but reads.
  const jiraAfter = (await (await request.get(`${FAKE_JIRA}/_fake/calls`)).json().catch(() => [])) as { method?: string; path?: string }[];
  const writes = jiraAfter.slice(jiraBefore.length).filter((c) => c.method && c.method !== "GET" && !String(c.path).includes("/search"));
  expect(writes).toEqual([]);
});
