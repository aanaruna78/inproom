import { spawn, type ChildProcess } from "node:child_process";
import { createServer, request as httpRequest } from "node:http";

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
    env: { ...process.env, INPROOM_CONFLUENCE_ALLOWED_HOSTS: "*.atlassian.net,http://localhost:18092", INPROOM_JIRA_ALLOWED_HOSTS: "*.atlassian.net,http://localhost:18091" },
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

test("QA36 Jira requirement to supporting document works without JavaScript", async ({ browser, request }) => {
  test.setTimeout(180_000);
  const { projectId, alice } = await setUp(request);
  expect((await request.post("http://localhost:18091/_fake/reset")).status()).toBe(204);
  const connection = await request.post(`${API}/v1/connections`, { headers: alice, data: {
    provider: "jira", display_name: `QA36 Jira ${Date.now()}`, base_url: "http://localhost:18091", email: EMAIL,
    token: "ATATT3xFfGF0VALID00000000000000000000000000000000000000000000000000000000=AB12CD34",
  }});
  expect(connection.status()).toBe(201);
  const cid = (await connection.json()).id;
  expect((await request.put(`${API}/v1/projects/${projectId}/sources/jira/${cid}:ABC`, { headers: alice })).status()).toBe(200);
  expect((await request.post(`${API}/v1/projects/${projectId}/documents`, { headers: alice, multipart: {
    file: { name: "requirement-support.md", mimeType: "text/markdown", buffer: Buffer.from("# Requirement support\n\nThe implementation of ABC-2 follows /pages/101.") },
  }})).status()).toBe(201);
  await expect(async () => {
    const r = await request.get(`${API}/v1/projects/${projectId}/graph/trace?key=jira:ABC-2`, { headers: alice });
    expect(r.status()).toBe(200);
    expect(JSON.stringify(await r.json())).toContain("requirement-support.md");
  }).toPass({ timeout: 90_000 });
  const page = await signedInPage(browser, `/projects/${projectId}/knowledge?kind=jira`, "dave", { javaScriptEnabled: false });
  await expect(page.getByTestId("item-list")).not.toBeEmpty();
  await page.goto(`/projects/${projectId}/knowledge?node=jira:ABC-2`);
  await expect(page.getByTestId("inspector")).toBeVisible();
  await expect(page.getByTestId("supporting-documents")).toContainText("requirement-support.md");
  await page.getByTestId("supporting-documents").getByRole("link", { name: "requirement-support.md" }).click();
  await expect(page.getByTestId("item-freshness")).toHaveText("current");
  await shot(page, "qa36-jira-no-javascript");
  await page.context().close();
});

test("QA36 saved snapshots remain discoverable beyond ten versions", async ({ browser, request }) => {
  test.fail(true, "INPROOM-232: fixed in its own commit");
  test.setTimeout(180_000);
  const { projectId, alice } = await setUp(request);
  for (let i = 1; i <= 11; i++) {
    const uploaded = await request.post(`${API}/v1/projects/${projectId}/documents`, { headers: alice, multipart: {
      file: { name: `adr-qa36-${i}.md`, mimeType: "text/markdown", buffer: Buffer.from(`# ADR ${i}\n\n## Decision\n\nUse approach number ${i}.`) },
    }});
    expect(uploaded.status()).toBe(201);
    const doc = (await uploaded.json()).document_id;
    await expect(async () => expect((await request.get(`${API}/v1/projects/${projectId}/graph/nodes/doc:${doc}`, { headers: alice })).status()).toBe(200)).toPass({ timeout: 30_000 });
    const r = await request.post(`${API}/v1/projects/${projectId}/memory/snapshots`, { headers: alice, data: { reason: `QA version ${i}` } });
    expect(r.status()).toBe(201);
  }
  const versions = await (await request.get(`${API}/v1/projects/${projectId}/memory/snapshots?limit=200`, { headers: alice })).json();
  expect(versions.items.length).toBeGreaterThanOrEqual(11);
  const page = await signedInPage(browser, `/projects/${projectId}/knowledge`, "dave");
  await expect(page.getByTestId("snapshot-list").getByRole("link")).toHaveCount(10);
  await shot(page, "qa36-snapshot-truncation");
  const section = page.locator('section[aria-labelledby="browse-memory"]');
  expect(await section.getByRole("link", { name: "Version 1", exact: true }).count() +
    await section.getByRole("link", { name: /next|older|more/i }).count(), "11 saved snapshots: Version 1 is silently inaccessible").toBeGreaterThan(0);
  await page.context().close();
});

test("QA36 partial API failures are reported with their trace IDs", async ({ browser, request }) => {
  test.fail(true, "INPROOM-233: fixed in its own commit");
  test.setTimeout(120_000);
  const { projectId, alice } = await setUp(request);
  const saved = await request.post(`${API}/v1/projects/${projectId}/memory/snapshots`, { headers: alice, data: { reason: "QA outage baseline" } });
  expect([200, 201]).toContain(saved.status()); // 200: identical to the version the test above saved
  expect((await (await request.get(`${API}/v1/projects/${projectId}/memory/snapshots`, { headers: alice })).json()).items.length).toBeGreaterThan(0);
  expect((await (await request.get(`${API}/v1/projects/${projectId}/graph/trace?key=confluence:101`, { headers: alice })).json()).paths.length).toBeGreaterThan(0);
  let failedPath = "/graph/trace";
  const proxy = createServer((incoming, outgoing) => {
    if (incoming.url?.split("?")[0].endsWith(failedPath)) {
      outgoing.writeHead(503, { "Content-Type": "application/problem+json", "X-Trace-Id": "qa36-fault-proof" });
      outgoing.end(JSON.stringify({ type: "about:blank", status: 503, title: "QA upstream unavailable", code: "QA_UPSTREAM_UNAVAILABLE", detail: "Controlled QA dependency outage", trace_id: "qa36-fault-proof" }));
      return;
    }
    const upstream = httpRequest(`http://localhost:8000${incoming.url}`, { method: incoming.method, headers: incoming.headers }, (response) => {
      outgoing.writeHead(response.statusCode!, response.headers);
      response.pipe(outgoing);
    });
    upstream.on("error", () => { outgoing.writeHead(502); outgoing.end(); });
    incoming.pipe(upstream);
  });
  await new Promise<void>((resolve) => proxy.listen(8002, resolve));
  extra.push(spawn("npx", ["next", "start", "--port", "3002"], { detached: true, stdio: "ignore", env: { ...process.env, INPROOM_API_URL: "http://localhost:8002" } }));
  try {
    await expect(async () => expect((await request.get("http://localhost:3002/")).ok()).toBe(true)).toPass({ timeout: 60_000 });
    const page = await signedInPage(browser, `/projects/${projectId}/knowledge`, "dave");
    for (const path of ["/graph/trace", "/memory/snapshots"]) {
      failedPath = path;
      const unavailable = await request.get(`http://localhost:8002/v1/projects/${projectId}${path}?key=confluence:101`, { headers: alice });
      expect(unavailable.status()).toBe(503);
      expect((await unavailable.json()).trace_id).toBe("qa36-fault-proof");
      await page.goto(`http://localhost:3002/projects/${projectId}/knowledge?node=confluence:101`);
      await expect(page.getByTestId("inspector")).toBeVisible();
      await shot(page, `qa36-silent-${path.split("/").pop()}-failure`);
      expect.soft(await page.getByTestId("explorer-error").allTextContents(), `${path} 503 is silently concealed`).toEqual(expect.arrayContaining([expect.stringContaining("qa36-fault-proof")]));
    }
    await page.context().close();
  } finally {
    await new Promise<void>((resolve) => proxy.close(() => resolve()));
  }
});

test("QA36 1920px and half width reflow preserve graph and evidence", async ({ browser, request }) => {
  const { projectId } = await setUp(request);
  const page = await signedInPage(browser, `/projects/${projectId}/knowledge?node=confluence:101`, "dave");
  for (const width of [1920, 640]) {
    await page.setViewportSize({ width, height: 900 });
    await expect(page.getByTestId("inspector")).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true);
    await accessible(page, `QA36 reflow ${width}`);
    await shot(page, `qa36-reflow-${width}`);
  }
  await page.context().close();
});

