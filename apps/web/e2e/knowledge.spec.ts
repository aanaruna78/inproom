import { spawn, type ChildProcess } from "node:child_process";

import { expect, test, type APIRequestContext, type Browser, type Page } from "@playwright/test";

/**
 * INPROOM-36 (E04-S05): the Knowledge Explorer. A project with a Confluence space (fake on :18092) and an
 * uploaded document is synced by a tenant-scoped worker; members browse sources and items, inspect evidence,
 * search, follow the graph and trace to supporting documents. Unauthorized users see nothing.
 */

const SHOTS = process.env.E2E_SCREENSHOT_DIR;
const API = "http://localhost:8000";
const FAKE = "http://localhost:18092";
const TOKEN_URL = "http://localhost:18080/realms/inproom/protocol/openid-connect/token";
const EMAIL = "bot@acme.example";
const VALID_TOKEN = "ATATT3xFfGF0CONFLUENCE0000000000000000000000000000000000000000000000000=CF12AB34";

async function shot(page: Page, name: string) {
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true });
}

async function auth(request: APIRequestContext, username: string) {
  const r = await request.post(TOKEN_URL, {
    form: { grant_type: "password", client_id: "inproom-dev-cli", username, password: `${username}-local` },
  });
  return { Authorization: `Bearer ${(await r.json()).access_token}` };
}

async function signedInPage(browser: Browser, path: string, username: string, options = {}) {
  const page = await (await browser.newContext(options)).newPage();
  await page.goto(path);
  await page.locator("#username").fill(username);
  await page.locator("#password").fill(`${username}-local`);
  await page.locator("#kc-login").click();
  await expect(page.getByTestId("signed-in-user")).toBeVisible();
  return page;
}

let worker: ChildProcess | undefined;
test.afterAll(() => {
  worker?.kill("SIGTERM");
});

type World = { projectId: string; doc: string; alice: Record<string, string> };
let world: World | undefined;

async function setUp(request: APIRequestContext): Promise<World> {
  if (world) return world;
  expect((await request.post(`${FAKE}/_fake/reset`)).status()).toBe(204);
  const run = Date.now().toString(36).slice(-5);
  const alice = await auth(request, "alice");
  const ws = await (await request.post(`${API}/v1/workspaces`, { headers: alice, data: { slug: `kx-${run}`, name: `Knowledge ${run}` } })).json();
  const project = await (
    await request.post(`${API}/v1/workspaces/${ws.id}/projects`, {
      headers: alice,
      data: { key: `KX${run.toUpperCase().replace(/[^A-Z0-9]/g, "")}`.slice(0, 10), name: `Knowledge project ${run}` },
    })
  ).json();
  const dave = await (await request.get(`${API}/v1/me`, { headers: await auth(request, "dave") })).json();
  await request.put(`${API}/v1/projects/${project.id}/members/${dave.user_id}`, { headers: alice, data: { roles: ["developer"] } });
  const connection = await (
    await request.post(`${API}/v1/connections`, {
      headers: alice,
      data: { provider: "confluence", display_name: `Confluence ${run}`, base_url: FAKE, email: EMAIL, token: VALID_TOKEN },
    })
  ).json();
  expect(
    (await request.put(`${API}/v1/projects/${project.id}/sources/confluence/${connection.id}:ENG`, { headers: alice, data: { required_labels: ["approved"] } })).status(),
  ).toBe(200);
  const doc = await (
    await request.post(`${API}/v1/projects/${project.id}/documents`, {
      headers: alice,
      multipart: {
        file: {
          name: "invoicing-notes.md",
          mimeType: "text/markdown",
          buffer: Buffer.from("# Invoicing notes\n\nThe invoice PDF design follows /pages/101 (Architecture)."),
        },
      },
    })
  ).json();
  const tenantId = (await (await request.get(`${API}/v1/me`, { headers: alice })).json()).tenant_id;
  worker = spawn("uv", ["run", "python", "-m", "app.worker", "--poll", "1", "--tick", "1", "--tenant", tenantId], {
    cwd: "../api",
    env: { ...process.env, INPROOM_CONFLUENCE_ALLOWED_HOSTS: "*.atlassian.net,http://localhost:18092" },
    stdio: "ignore",
  });
  // Ready when the derive and graph jobs have caught up: the document's node links to the Architecture page.
  await expect(async () => {
    const r = await request.get(`${API}/v1/projects/${project.id}/graph/nodes/doc:${doc.document_id}`, { headers: alice });
    expect(r.status()).toBe(200);
    expect(JSON.stringify(await r.json())).toContain("confluence:101");
  }).toPass({ timeout: 90_000 });
  world = { projectId: project.id, doc: doc.document_id, alice };
  return world;
}

test("browse sources and items, inspect evidence and freshness", async ({ browser, request }) => {
  test.setTimeout(180_000);
  const { projectId } = await setUp(request);
  const page = await signedInPage(browser, `/projects/${projectId}`, "dave");
  await page.getByTestId("knowledge-link").click();
  await expect(page.getByRole("heading", { name: "Knowledge Explorer" })).toBeVisible();
  await expect(page.getByTestId("source-health")).toContainText("ENG");
  await expect(page.getByTestId("inspector-empty")).toBeVisible();

  // Documents (uploads): no provider location
  await page.getByRole("link", { name: "invoicing-notes.md" }).click();
  await expect(page.getByTestId("inspector")).toContainText("invoicing-notes.md");
  await expect(page.getByTestId("no-original")).toBeVisible();

  // Confluence pages: canonical revision, freshness, access scope, original link
  await page.getByRole("navigation", { name: "Item kinds" }).getByRole("link", { name: "Confluence pages" }).click();
  await page.getByTestId("item-list").getByRole("link", { name: "Architecture" }).click();
  const inspector = page.getByTestId("inspector");
  await expect(inspector.getByRole("heading", { name: "Architecture" })).toBeVisible();
  await expect(page.getByTestId("item-freshness")).toHaveText("current");
  await expect(page.getByTestId("revision-facts")).toContainText("Provider version");
  await expect(page.getByTestId("access-scope")).toContainText("trusted");
  await expect(page.getByTestId("indexed-at")).not.toHaveText("not indexed for search yet");
  await expect(page.getByTestId("open-original")).toHaveAttribute("href", /pages\/101/);
  await expect(page.getByTestId("item-list").getByRole("link", { name: "Architecture" })).toHaveAttribute("aria-current", "true");
  await expect(page.getByTestId("item-list")).not.toContainText("Leads only"); // restricted: never listed
  await shot(page, "inproom-36-explorer-inspect");
});

test("another tenant and non-members see not found", async ({ browser, request }) => {
  test.setTimeout(180_000);
  const { projectId } = await setUp(request);
  for (const user of ["erin", "bob"]) {
    const page = await signedInPage(browser, `/projects/${projectId}/knowledge`, user);
    await expect(page.getByRole("heading", { name: "404 - Not found" })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Knowledge Explorer" })).toHaveCount(0);
    await expect(page.locator("body")).not.toContainText("Architecture");
  }
});

test("search: cited, explained results; insufficient evidence stated plainly", async ({ browser, request }) => {
  test.setTimeout(180_000);
  const { projectId } = await setUp(request);
  const page = await signedInPage(browser, `/projects/${projectId}/knowledge`, "dave");
  const form = page.getByRole("search", { name: "Search knowledge" });
  await form.getByLabel("Search knowledge").fill("invoice PDF design");
  await form.getByRole("button", { name: "Search" }).click();
  await expect(page.getByTestId("result-count")).toContainText("for “invoice PDF design” (hybrid");
  const hit = page.getByTestId("search-hit").filter({ hasText: "invoicing-notes.md" });
  await expect(hit.getByTestId("hit-citation")).toContainText("upload:");
  await expect(hit).toContainText("keyword #");
  await hit.getByRole("link", { name: "invoicing-notes.md" }).click();
  await expect(page.getByTestId("inspector")).toContainText("invoicing-notes.md");
  await expect(page.getByTestId("result-count")).toBeVisible(); // the search stays while inspecting
  await shot(page, "inproom-36-explorer-search");

  // Filters: kind and keyword mode
  await form.getByLabel("Search knowledge").fill("architecture");
  await form.getByLabel("Mode").selectOption("keyword");
  await form.getByLabel("Kind").selectOption("confluence");
  await form.getByRole("button", { name: "Search" }).click();
  await expect(page.getByTestId("result-count")).toContainText("(keyword");
  await expect(page.getByTestId("search-hit").first()).toContainText("Architecture");
  for (const citation of await page.getByTestId("hit-citation").allTextContents()) expect(citation).toMatch(/^confluence:/);

  // Nothing relevant: an explicit verdict, not padding
  await form.getByLabel("Search knowledge").fill("zebra quantum marmalade");
  await form.getByLabel("Mode").selectOption("hybrid");
  await form.getByLabel("Kind").selectOption("");
  await form.getByRole("button", { name: "Search" }).click();
  await expect(page.getByTestId("insufficient-evidence")).toContainText("Not enough evidence");
  await expect(page.getByTestId("search-hit")).toHaveCount(0);

  // A query with nothing to search for is an actionable error with a trace id; the page stays usable
  await form.getByLabel("Search knowledge").fill("-cache");
  await form.getByRole("button", { name: "Search" }).click();
  await expect(page.getByTestId("explorer-error")).toContainText("no searchable terms");
  await expect(page.getByTestId("explorer-error")).toContainText("trace ");
  await expect(page.getByTestId("source-health")).toContainText("ENG");

  // Repeated parameters are tolerated: the first wins
  await page.goto(`/projects/${projectId}/knowledge?q=architecture&q=zebra`);
  await expect(page.getByTestId("result-count")).toContainText("for “architecture”");
});

test("a result opens the revision it cites, even after the item changes", async ({ browser, request }) => {
  test.setTimeout(180_000);
  const { projectId, doc, alice } = await setUp(request);
  const page = await signedInPage(browser, `/projects/${projectId}/knowledge?q=invoice`, "dave");
  const replaced = await request.put(`${API}/v1/projects/${projectId}/documents/${doc}`, {
    headers: { ...alice, "If-Match": '"1"' },
    multipart: { file: { name: "invoicing-notes.md", mimeType: "text/markdown", buffer: Buffer.from("# Invoicing notes\n\nRewritten.") } },
  });
  expect(replaced.status()).toBe(200);
  await page.getByTestId("search-hit").getByRole("link", { name: "invoicing-notes.md" }).click();
  await expect(page.getByTestId("revision-facts")).toContainText("1 (current: 2)");
  await expect(page.getByTestId("item-freshness")).toHaveText("superseded");
  // Browsing to the item shows the current revision
  await page.getByTestId("item-list").getByRole("link", { name: "invoicing-notes.md" }).click();
  await expect(page.getByTestId("item-freshness")).toHaveText("current");
});

test("graph, equivalent table, and trace to supporting documents with freshness", async ({ browser, request }) => {
  test.setTimeout(180_000);
  const { projectId, alice } = await setUp(request);
  // The notes were replaced by an earlier test: upload another document that mentions the page.
  const upload = async (name: string, text: string) =>
    (await (
      await request.post(`${API}/v1/projects/${projectId}/documents`, {
        headers: alice,
        multipart: { file: { name, mimeType: "text/markdown", buffer: Buffer.from(text) } },
      })
    ).json()).document_id as string;
  const spec = await upload("invoice-spec.md", "# Spec\n\nThe invoice layout follows /pages/101 and ticket OLD-9.");
  const alone = await upload("alone.md", "# Alone\n\nNo references.");
  for (const id of [spec, alone])
    await expect(async () => {
      expect((await request.get(`${API}/v1/projects/${projectId}/graph/nodes/doc:${id}`, { headers: alice })).status()).toBe(200);
      const r = await request.get(`${API}/v1/projects/${projectId}/graph/status`, { headers: alice });
      expect((await r.json()).pending).toBe(0);
    }).toPass({ timeout: 60_000 });

  const page = await signedInPage(browser, `/projects/${projectId}/knowledge`, "dave");
  await page.getByTestId("item-list").getByRole("link", { name: "invoice-spec.md" }).click();
  const table = page.getByTestId("edge-table");
  await expect(table).toContainText("Architecture");
  await expect(table.getByTestId("edge-row").filter({ hasText: "Architecture" })).toContainText("inferred");
  await expect(table.getByTestId("edge-row").filter({ hasText: "Architecture" })).toContainText("current");
  await expect(table.getByRole("row", { name: "mentions → jira:OLD-9" })).toContainText("not in this project");
  // The picture links exactly the resolvable rows of the table
  await expect(page.getByTestId("graph-node")).toHaveCount(await table.getByTestId("edge-row").getByRole("link").count());
  const support = page.getByTestId("supporting-document").filter({ hasText: "Architecture" });
  await expect(support).toContainText("mentions (inferred, current)");
  await expect(support).toContainText("The invoice layout follows");
  await shot(page, "inproom-36-explorer-graph");

  // Table view hides the picture, keeps every row
  await page.getByTestId("view-toggle").click();
  await expect(page.getByTestId("graph-picture")).toHaveCount(0);
  await expect(table).toContainText("Architecture");
  await page.getByTestId("view-toggle").click();

  // Follow the trace with the keyboard, then check freshness and the original
  await support.getByRole("link", { name: "Architecture" }).focus();
  await page.keyboard.press("Enter");
  await expect(page.getByTestId("inspector").getByRole("heading", { name: "Architecture" })).toBeVisible();
  await expect(page.getByTestId("item-freshness")).toHaveText("current");
  await expect(page.getByTestId("open-original")).toBeVisible();
  await expect(page.getByTestId("edge-table")).toContainText("invoice-spec.md");

  await page.goto(`/projects/${projectId}/knowledge?node=doc:${alone}`);
  await expect(page.getByTestId("graph-empty")).toBeVisible();
  await page.goto(`/projects/${projectId}/knowledge?node=jira:NOPE-1`);
  await expect(page.getByTestId("explorer-error")).toContainText("Graph node not found");
});
