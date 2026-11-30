import { spawn, type ChildProcess } from "node:child_process";

import AxeBuilder from "@axe-core/playwright";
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
const extra: ChildProcess[] = [];
/** Own process groups: `uv run` and `next` spawn children that must stop too. */
function stop(p?: ChildProcess) {
  try {
    if (p?.pid) process.kill(-p.pid, "SIGTERM");
  } catch {
    /* already gone */
  }
}
test.afterAll(async ({ request }) => {
  stop(worker);
  extra.forEach(stop);
  await request.post(`${FAKE}/_fake/reset`);
});

/** No serious or critical accessibility violation in the page's current state (WCAG 2.x A and AA). */
async function accessible(page: Page, state: string) {
  const { violations } = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]).analyze();
  const bad = violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(" | ")}`), state).toEqual([]);
}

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
    detached: true,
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

test("accessible, responsive and themed: every state, light and dark, wide and narrow", async ({ browser, request }) => {
  test.setTimeout(240_000);
  const { projectId } = await setUp(request);
  const base = `/projects/${projectId}/knowledge`;
  const item = `${base}?kind=confluence&node=confluence:101`;
  const states: [string, string][] = [
    ["start", base],
    ["item, graph and trace", item],
    ["table view", `${item}&view=table`],
    ["results", `${base}?q=architecture`],
    ["insufficient", `${base}?q=zebra+quantum+marmalade`],
    ["error", `${base}?q=-cache`],
    ["compact", `${item}&density=compact`],
  ];
  for (const colorScheme of ["light", "dark"] as const) {
    const page = await signedInPage(browser, base, "dave", { colorScheme });
    for (const width of [1440, 1280, 820, 390]) {
      await page.setViewportSize({ width, height: 900 });
      for (const [name, url] of states) {
        await page.goto(url);
        await expect(page.getByRole("heading", { name: "Knowledge Explorer" })).toBeVisible();
        const wide = await page.evaluate(() => {
          const limit = document.documentElement.clientWidth;
          if (document.documentElement.scrollWidth <= limit) return [];
          return [...document.querySelectorAll("body *")]
            .filter((el) => el.getBoundingClientRect().right > limit + 1 && !el.closest(".table-scroll, figure.graph"))
            .map((el) => `${el.tagName}.${el.getAttribute("class") ?? ""}`)
            .concat(`page is ${document.documentElement.scrollWidth}px wide`);
        });
        expect(wide, `${name} at ${width} (${colorScheme}): wider than the page`).toEqual([]);
        await accessible(page, `${name} at ${width} (${colorScheme})`);
      }
    }
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto(item);
    await shot(page, `inproom-36-explorer-${colorScheme}`);
    const canvas = await page.evaluate(() => getComputedStyle(document.body).backgroundColor);
    expect(canvas).toBe(colorScheme === "dark" ? "rgb(15, 23, 34)" : "rgb(246, 248, 252)");
  }

  // Narrow: the side panes are drawers, operable by keyboard; the selection survives
  const page = await signedInPage(browser, base, "dave", { viewport: { width: 390, height: 844 } });
  await page.goto(item);
  await shot(page, "inproom-36-explorer-narrow");
  for (const [drawer, content] of [["Browse sources", "source-health"], ["Inspector", "inspector"]] as const) {
    const summary = page.locator("summary", { hasText: drawer });
    await expect(page.getByTestId(content)).toBeVisible();
    await summary.focus();
    await page.keyboard.press("Enter");
    await expect(page.getByTestId(content)).toBeHidden();
    await page.keyboard.press("Enter");
    await expect(page.getByTestId(content)).toBeVisible();
  }
  await page.getByTestId("view-toggle").click();
  await expect(page.getByTestId("inspector").getByRole("heading", { name: "Architecture" })).toBeVisible();
  // Density switches both ways and keeps the selection
  await page.getByRole("link", { name: "Compact density" }).click();
  await expect(page.locator("main.explorer.compact")).toBeVisible();
  await page.getByRole("link", { name: "Comfortable density" }).click();
  await expect(page.locator("main.explorer.compact")).toHaveCount(0);
  await expect(page.getByTestId("inspector").getByRole("heading", { name: "Architecture" })).toBeVisible();
});

test("an empty project guides the next step", async ({ browser, request }) => {
  const alice = await auth(request, "alice");
  const run = Date.now().toString(36).slice(-5);
  const ws = await (await request.post(`${API}/v1/workspaces`, { headers: alice, data: { slug: `ke-${run}`, name: `Empty ${run}` } })).json();
  const project = await (
    await request.post(`${API}/v1/workspaces/${ws.id}/projects`, {
      headers: alice,
      data: { key: `KE${run.toUpperCase().replace(/[^A-Z0-9]/g, "")}`.slice(0, 10), name: `Empty project ${run}` },
    })
  ).json();
  const page = await signedInPage(browser, `/projects/${project.id}/knowledge`, "alice");
  await expect(page.getByTestId("no-sources").getByRole("link")).toHaveAttribute("href", `/projects/${project.id}/sources`);
  await expect(page.getByTestId("no-items")).toBeVisible();
  await accessible(page, "empty project");
  await page.goto(`/projects/${project.id}/knowledge?q=anything`);
  await expect(page.getByTestId("insufficient-evidence")).toContainText("no searchable content");
});

test("large graph: the picture is capped, the table and the item list page through everything", async ({ browser, request }) => {
  test.setTimeout(240_000);
  const { projectId, alice } = await setUp(request);
  for (let i = 1; i <= 30; i++) {
    const r = await request.post(`${API}/v1/projects/${projectId}/documents`, {
      headers: alice,
      multipart: { file: { name: `note-${String(i).padStart(2, "0")}.md`, mimeType: "text/markdown", buffer: Buffer.from(`# Note ${i}\n\nSee /pages/102 for step ${i}.`) } },
    });
    expect(r.status()).toBe(201);
  }
  let links = 0;
  await expect(async () => {
    const node = await (await request.get(`${API}/v1/projects/${projectId}/graph/nodes/confluence:102`, { headers: alice })).json();
    links = node.incoming.length + node.outgoing.length;
    expect(node.incoming.filter((e: { kind: string }) => e.kind === "mentions").length).toBe(30);
  }).toPass({ timeout: 120_000 });
  const page = await signedInPage(browser, `/projects/${projectId}/knowledge?node=confluence:102`, "dave");
  await expect(page.locator('[data-testid="graph-picture"] line')).toHaveCount(24);
  await expect(page.getByTestId("graph-more")).toContainText("more are listed in the table");
  await accessible(page, "large graph");
  await shot(page, "inproom-36-explorer-large");
  // Sorted by item; every link appears exactly once across the pages
  await page.getByTestId("edge-table").getByRole("link", { name: "Item", exact: true }).click();
  await expect(page.locator('th[aria-sort="ascending"]')).toHaveText("Item");
  const seen: string[] = [];
  for (;;) {
    seen.push(...(await page.getByTestId("edge-row").evaluateAll((rows) => rows.map((r) => `${r.children[0].textContent} ${r.children[1].textContent}`))));
    const next = page.getByTestId("edges-next");
    if ((await next.count()) === 0) break;
    const href = await next.getAttribute("href");
    await next.click();
    await page.waitForURL((u) => u.pathname + u.search === href);
  }
  expect(seen.length).toBe(links);
  expect(new Set(seen).size).toBe(links);
  // Browse pages through every document once
  await page.goto(`/projects/${projectId}/knowledge`);
  const names = new Set(await page.getByTestId("item-list").getByRole("link").allTextContents());
  expect(names.size).toBe(25);
  await page.getByTestId("items-next").click();
  await page.waitForURL(/cursor=/);
  const second = await page.getByTestId("item-list").getByRole("link").allTextContents();
  expect(second.filter((n) => names.has(n))).toEqual([]);
  for (let i = 1; i <= 30; i++) expect([...names, ...second]).toContain(`note-${String(i).padStart(2, "0")}.md`);
});

test("degraded search: a real embedding outage falls back to keyword and says so", async ({ browser, request }) => {
  test.setTimeout(180_000);
  const { projectId } = await setUp(request);
  // A second API whose embedding provider is unreachable, and a second web server in front of it. Cookies
  // are per host, not per port: signing in on :3000 signs in on :3001 too.
  extra.push(
    spawn("uv", ["run", "uvicorn", "app.main:app", "--port", "8001"], {
      cwd: "../api",
      detached: true,
      stdio: "ignore",
      env: {
        ...process.env,
        INPROOM_EMBEDDING_PROVIDER: "openai-compatible",
        INPROOM_EMBEDDING_BASE_URL: "http://localhost:9",
        INPROOM_EMBEDDING_ALLOWED_HOSTS: "http://localhost:9",
      },
    }),
    spawn("npx", ["next", "start", "--port", "3001"], { detached: true, stdio: "ignore", env: { ...process.env, INPROOM_API_URL: "http://localhost:8001" } }),
  );
  for (const url of ["http://localhost:8001/healthz", "http://localhost:3001/"])
    await expect(async () => expect((await request.get(url)).ok()).toBe(true)).toPass({ timeout: 60_000 });
  const page = await signedInPage(browser, `/projects/${projectId}/knowledge`, "dave");
  const url = `http://localhost:3001/projects/${projectId}/knowledge?q=architecture`;
  await page.goto(url);
  await expect(page.getByTestId("search-degraded")).toContainText("keyword matching only");
  await expect(page.getByTestId("search-hit").first()).toContainText("Architecture");
  await accessible(page, "degraded");
  await shot(page, "inproom-36-explorer-degraded");
  await page.goto(`${url}&mode=semantic`);
  await expect(page.getByTestId("explorer-error")).toContainText("Embedding provider unavailable");
});

test("freshness filters: stale sources are shown as stale, and can be excluded", async ({ browser, request }) => {
  test.setTimeout(180_000);
  const { projectId, alice } = await setUp(request);
  const page = await signedInPage(browser, `/projects/${projectId}/knowledge`, "dave");
  const url = `/projects/${projectId}/knowledge?q=architecture&kinds=confluence`;
  await page.goto(`${url}&days=1`); // retrieved moments ago
  await expect(page.getByTestId("search-hit").first()).toContainText("current");

  // Syncs start failing: this worker may not reach the provider
  stop(worker);
  const tenantId = (await (await request.get(`${API}/v1/me`, { headers: alice })).json()).tenant_id;
  worker = spawn("uv", ["run", "python", "-m", "app.worker", "--poll", "1", "--tick", "1", "--tenant", tenantId], {
    cwd: "../api",
    env: { ...process.env, INPROOM_CONFLUENCE_ALLOWED_HOSTS: "*.atlassian.net" },
    stdio: "ignore",
    detached: true,
  });
  const sources = await (await request.get(`${API}/v1/projects/${projectId}/sources/sync-status`, { headers: alice })).json();
  const reconcile = await request.post(`${API}/v1/projects/${projectId}/sources/confluence/${sources.sources[0].source_id}/reconcile`, { headers: alice });
  expect(reconcile.status()).toBe(202);
  const health = async () => {
    const r = await request.get(`${API}/v1/projects/${projectId}/sources/sync-status`, { headers: alice });
    return (await r.json()).sources[0].health as string;
  };
  await expect(async () => expect(await health()).toBe("failing")).toPass({ timeout: 90_000 });
  await page.goto(url);
  await expect(page.getByTestId("source-health")).toContainText("failing");
  await expect(page.getByTestId("search-hit").first()).toContainText("stale");
  await shot(page, "inproom-36-explorer-stale");
  await page.getByTestId("search-hit").first().getByRole("link").click();
  await expect(page.getByTestId("item-freshness")).toHaveText("stale");
  await expect(page.getByTestId("freshness-reasons")).toContainText("SOURCE_SYNC_FAILING");
  await accessible(page, "stale item");
  await page.getByLabel("Exclude stale sources").check();
  await page.getByRole("button", { name: "Search" }).click();
  await expect(page.getByTestId("insufficient-evidence")).toContainText("freshness filters exclude all of it");
  await expect(page.getByTestId("search-hit")).toHaveCount(0);
});

test("memory snapshots: every version is reachable exactly once, and the selection survives paging", async ({ browser, request }) => {
  test.setTimeout(240_000);
  const { projectId, alice } = await setUp(request);
  let version = 0;
  for (let i = 1; version < 23; i++) {
    // A decision in the project's memory changes with each upload, so each snapshot is a new version.
    const doc = await (
      await request.post(`${API}/v1/projects/${projectId}/documents`, {
        headers: alice,
        multipart: { file: { name: `ADR-${i} choice.md`, mimeType: "text/markdown", buffer: Buffer.from(`# ADR-${i}\n\nChoice ${i}.`) } },
      })
    ).json();
    expect(doc.document_id).toBeTruthy();
    const r = await request.post(`${API}/v1/projects/${projectId}/memory/snapshots`, { headers: alice, data: { reason: `version ${i}` } });
    expect([200, 201]).toContain(r.status());
    version = (await r.json()).version;
  }
  const page = await signedInPage(browser, `/projects/${projectId}/knowledge?kind=confluence&node=confluence:101`, "dave");
  const seen: string[] = [];
  for (const range of ["Versions 23 to 14 of 23", "Versions 13 to 4 of 23", "Versions 3 to 1 of 23"]) {
    await expect(page.getByTestId("snapshot-range")).toHaveText(range);
    await expect(page.getByTestId("inspector").getByRole("heading", { name: "Architecture" })).toBeVisible();
    seen.push(...(await page.getByTestId("snapshot-list").getByRole("link").allTextContents()));
    if (seen.length < 23) await page.getByTestId("snapshots-older").click();
  }
  expect(seen).toEqual(Array.from({ length: 23 }, (_, i) => `Version ${23 - i}`));
  await expect(page.getByTestId("snapshots-older")).toHaveCount(0);
  await page.getByRole("link", { name: "Version 1", exact: true }).click();
  await expect(page.getByTestId("snapshot-markdown")).toContainText("Project memory");
  await page.goto(`/projects/${projectId}/knowledge?before=abc`); // not a version: the newest page
  await expect(page.getByTestId("snapshot-range")).toHaveText("Versions 23 to 14 of 23");
});
