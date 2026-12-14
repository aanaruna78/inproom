import { execFileSync, spawn, type ChildProcess } from "node:child_process";
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import AxeBuilder from "@axe-core/playwright";
import { expect, test, type APIRequestContext, type Browser, type Page } from "@playwright/test";

/**
 * INPROOM-307 / story INPROOM-46: Requirements Gathering in the browser, against the real API, worker and
 * database; the model is the fake on :18093 (`--requirements`). Upload several kinds of documents (one
 * refused), type text, analyse, inspect citations, review, approve; short input; staleness; roles; 412.
 */

const SHOTS = process.env.E2E_SCREENSHOT_DIR;
const API = "http://localhost:8000";
const MODEL = "http://localhost:18093";
const TOKEN_URL = "http://localhost:18080/realms/inproom/protocol/openid-connect/token";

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

let worker: ChildProcess | undefined;
function stop(p?: ChildProcess) {
  try {
    if (p?.pid) process.kill(-p.pid, "SIGTERM");
  } catch {
    /* already gone */
  }
}
test.afterAll(() => stop(worker));

/** Real PDF and DOCX files, made by the API's own test fixtures. */
function fixtures(): Record<string, string> {
  const dir = mkdtempSync(join(tmpdir(), "inproom-req-"));
  execFileSync(
    "uv",
    [
      "run",
      "python",
      "-c",
      [
        "import sys, pathlib",
        "from tests import parsing_fixtures as fx",
        "d = pathlib.Path(sys.argv[1])",
        "(d / 'spec.pdf').write_bytes(fx.pdf(['Login\\nUsers sign in with the company SSO within 3 seconds.'], title='Spec'))",
        "(d / 'design.docx').write_bytes(fx.docx(lambda doc: (doc.add_heading('Export', 1), doc.add_paragraph('Finance managers export orders as CSV, at most 100000 rows.'))))",
      ].join("\n"),
      dir,
    ],
    { cwd: "../api" },
  );
  writeFileSync(join(dir, "notes.md"), "# Notes\n\nAudit every approval for 7 years.\n\n## Retention\n\nKeep exported reports for 90 days.\n");
  writeFileSync(join(dir, "plain.txt"), "The dashboard shows pending approvals, newest first.\n");
  writeFileSync(join(dir, "tool.exe"), Buffer.from([0x4d, 0x5a, 0x90, 0x00, 0x62, 0x69, 0x6e]));
  writeFileSync(join(dir, "rules.md"), "# Rules\n\nRefunds within 14 days.\n");
  writeFileSync(join(dir, "rules-v2.md"), "# Rules\n\nRefunds within 30 days.\n");
  return Object.fromEntries(["spec.pdf", "design.docx", "notes.md", "plain.txt", "tool.exe", "rules.md", "rules-v2.md"].map((n) => [n, join(dir, n)]));
}

type World = { projectId: string; alice: Record<string, string>; files: Record<string, string> };

async function setUp(request: APIRequestContext): Promise<World> {
  expect((await request.get(`${MODEL}/_fake/health`)).ok()).toBe(true);
  const run = Date.now().toString(36).slice(-5);
  const alice = await auth(request, "alice");
  const ws = await (await request.post(`${API}/v1/workspaces`, { headers: alice, data: { slug: `req-${run}`, name: `Requirements ${run}` } })).json();
  const project = await (
    await request.post(`${API}/v1/workspaces/${ws.id}/projects`, {
      headers: alice,
      data: { key: `RQ${run.toUpperCase().replace(/[^A-Z0-9]/g, "")}`.slice(0, 10), name: `Requirements project ${run}` },
    })
  ).json();
  for (const [user, role] of [
    ["dave", "developer"],
    ["erin", "viewer"],
  ] as const) {
    const me = await (await request.get(`${API}/v1/me`, { headers: await auth(request, user) })).json();
    await request.put(`${API}/v1/projects/${project.id}/members/${me.user_id}`, { headers: alice, data: { roles: [role] } });
  }
  const tenantId = (await (await request.get(`${API}/v1/me`, { headers: alice })).json()).tenant_id;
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
  worker = spawn("uv", ["run", "python", "-m", "app.worker", "--poll", "1", "--tick", "5", "--tenant", tenantId], {
    cwd: "../api",
    detached: true,
    env: {
      ...process.env,
      INPROOM_MODELS: JSON.stringify(models),
      INPROOM_MODEL_KEY_MAIN: "sk-canary-" + "k".repeat(30),
      INPROOM_MODEL_ALLOWED_HOSTS: MODEL,
      INPROOM_MODEL_LOCAL_ALLOWED_HOSTS: MODEL,
    },
    stdio: "ignore",
  });
  return { projectId: project.id, alice, files: fixtures() };
}

async function newDraft(page: Page, projectId: string, title: string, text: string) {
  await page.goto(`/projects/${projectId}/requirements`);
  const form = page.getByTestId("new-draft-form");
  await form.getByLabel("Title").fill(title);
  await form.getByTestId("draft-text").fill(text);
  await form.getByRole("button", { name: "Create draft" }).click();
  await expect(page.getByRole("heading", { level: 1 })).toContainText(title);
  return page.url().split("/").pop()!;
}

async function analysed(page: Page, timeout = 60_000) {
  await page.getByTestId("analyze").getByRole("button").click();
  await expect(page.getByTestId("analysis-state")).toHaveAttribute("data-state", "succeeded", { timeout });
}

test("upload, type, analyse, cite, review and approve; short input; stale; roles; concurrent edit", async ({ browser, request }) => {
  test.setTimeout(300_000);
  const w = await setUp(request);

  // The project page leads to Requirements; the empty list is accessible.
  const alice = await signedInPage(browser, `/projects/${w.projectId}`, "alice");
  await alice.getByTestId("requirements-link").click();
  await expect(alice.getByTestId("no-drafts")).toBeVisible();
  await accessible(alice, "empty list");

  // 1) A draft with typed text, then five files: four kinds that are read, one that is refused.
  const draft = await newDraft(alice, w.projectId, "Approvals", "Approvers see pending approvals.\n\nAn approval needs a reason of at most 500 characters.");
  await alice.getByTestId("upload-input").setInputFiles(["spec.pdf", "design.docx", "notes.md", "plain.txt", "tool.exe"].map((n) => w.files[n]));
  const results = alice.getByTestId("upload-results");
  await expect(results.locator('li[data-outcome="added"]')).toHaveCount(4);
  await expect(results.locator('li[data-outcome="rejected"]')).toContainText("tool.exe");
  await expect(results.locator('li[data-outcome="rejected"]')).toContainText("Upload a PDF, DOCX, Markdown, HTML or plain-text file");
  await expect(alice.getByTestId("draft-document")).toHaveCount(4);
  await expect(alice.getByTestId("parse-state").filter({ hasText: "read" }).filter({ hasNotText: "being" })).toHaveCount(4, { timeout: 60_000 });
  await accessible(alice, "documents uploaded");
  await shot(alice, "requirements-1-input");

  // 2) Analyse: every requirement cites a typed paragraph or a document section.
  await analysed(alice);
  const reqs = alice.getByTestId("requirement");
  const count = await reqs.count();
  expect(count).toBeGreaterThanOrEqual(4);
  await expect(alice.getByTestId("citation").first()).toBeVisible();
  await expect(alice.getByTestId("citation-withheld")).toHaveCount(0);
  await expect(alice.locator('[data-testid="citation"] a', { hasText: "spec.pdf" }).first()).toBeVisible();
  await expect(alice.locator('[data-testid="citation"]', { hasText: "Your text, paragraph 1" }).first()).toBeVisible();
  await expect(alice.getByTestId("approval-missing")).toContainText(`review ${count} more`);
  await accessible(alice, "analysed");
  await shot(alice, "requirements-2-analysed");

  // 2b) A citation opens its exact place (INPROOM-312): a non-first section of a document, and a typed paragraph.
  await alice.locator('[data-testid="citation"] a', { hasText: "Retention" }).first().click();
  const cited = alice.locator('[data-testid="source-section"][aria-current="location"]');
  await expect(cited).toHaveCount(1);
  await expect(cited).toContainText("Keep exported reports for 90 days.");
  await expect(cited).toBeInViewport();
  await expect(alice.getByTestId("source-section").first()).not.toHaveAttribute("aria-current", "location");
  expect(new URL(alice.url()).hash).toBe(`#${await cited.getAttribute("data-anchor")}`);
  await accessible(alice, "cited section");
  await shot(alice, "requirements-2b-cited-section");
  await alice.goBack();
  await alice.locator('[data-testid="citation"] a', { hasText: "Your text, paragraph 1" }).first().click();
  const para = alice.locator('[data-testid="source-paragraph"][aria-current="location"]');
  await expect(para).toHaveCount(1);
  await expect(para).toHaveAttribute("id", "p-1");
  await alice.goBack();
  await expect(alice.getByTestId("requirement")).toHaveCount(count);

  // 3) Review: confirm by keyboard, edit, reject, confirm the rest.
  const confirm1 = alice.getByRole("button", { name: "Confirm 1", exact: true });
  await confirm1.focus();
  await alice.keyboard.press("Enter");
  await expect(alice.getByLabel("Requirement 1", { exact: true }).getByTestId("review-state")).toHaveText("confirmed");
  await alice.getByText("Edit 2", { exact: true }).click();
  await alice.getByLabel("Requirement 2", { exact: true }).getByLabel("New wording").fill("Users sign in with Okta SSO within 3 seconds.");
  await alice.getByRole("button", { name: "Save 2", exact: true }).click();
  await expect(alice.getByLabel("Requirement 2", { exact: true }).getByTestId("review-state")).toHaveText("edited");
  await alice.getByRole("button", { name: "Reject 3", exact: true }).click();
  await expect(alice.getByLabel("Requirement 3", { exact: true }).getByTestId("review-state")).toHaveText("rejected");
  for (let n = 4; n <= count; n++) {
    await alice.getByRole("button", { name: `Confirm ${n}`, exact: true }).click();
    await expect(alice.getByLabel(`Requirement ${n}`, { exact: true }).getByTestId("review-state")).toHaveText("confirmed");
  }

  // 4) The developer edits but cannot approve; the viewer only reads.
  const dave = await signedInPage(browser, `/projects/${w.projectId}/requirements/${draft}`, "dave");
  await expect(dave.getByTestId("approval-not-yours")).toBeVisible();
  await expect(dave.getByTestId("save-draft")).toBeVisible();
  const erin = await signedInPage(browser, `/projects/${w.projectId}/requirements/${draft}`, "erin");
  await expect(erin.getByTestId("draft-text-readonly")).toBeVisible();
  await expect(erin.getByTestId("save-draft")).toHaveCount(0);
  await expect(erin.getByTestId("upload")).toHaveCount(0);
  await accessible(erin, "viewer");

  // 5) Approve: the baseline, and what comes next.
  await alice.getByTestId("approve").getByRole("button", { name: "Approve requirements" }).click();
  await expect(alice.getByTestId("baseline")).toContainText(`${count - 1} requirements`);
  await expect(alice.getByTestId("draft-status")).toHaveText("approved");
  await accessible(alice, "approved");
  await shot(alice, "requirements-3-approved");

  // 6) Only a sentence: the analysis says what is missing instead of inventing requirements.
  const short = await newDraft(alice, w.projectId, "Dashboard", "Provide an approval dashboard");
  await analysed(alice);
  await expect(alice.getByRole("heading", { name: "Not enough detail" })).toBeVisible();
  await expect(alice.getByRole("heading", { name: "No acceptance criteria" })).toBeVisible();
  await expect(alice.getByRole("heading", { name: "Missing constraints" })).toBeVisible();
  await expect(alice.getByTestId("requirement")).toHaveCount(1);
  await shot(alice, "requirements-4-short");

  // 7) Replacing a document makes the analysis stale; approval waits for a new analysis.
  await alice.getByTestId("upload-input").setInputFiles([w.files["rules.md"]]);
  await expect(alice.getByTestId("draft-document")).toHaveCount(1);
  await expect(alice.getByTestId("parse-state")).toHaveText("read", { timeout: 60_000 });
  await analysed(alice);
  await expect(alice.getByTestId("stale-banner")).toHaveCount(0);
  await alice.getByTestId("replace-1-rules.md-input").setInputFiles([w.files["rules-v2.md"]]);
  await expect(alice.getByTestId("stale-banner")).toBeVisible();
  await expect(alice.getByTestId("approval-missing")).toContainText("out of date");
  await accessible(alice, "stale");
  await shot(alice, "requirements-5-stale");

  // 8) Two people edit the same draft: the second save is told, and keeps their text.
  const other = await signedInPage(browser, `/projects/${w.projectId}/requirements/${short}`, "dave");
  await alice.getByTestId("draft-text").fill("Provide an approval dashboard for finance.");
  await alice.getByTestId("save-draft").getByRole("button", { name: "Save draft" }).click();
  await expect(alice.getByTestId("save-draft-success")).toBeVisible();
  await other.getByTestId("draft-text").fill("Dave's version");
  await other.getByTestId("save-draft").getByRole("button", { name: "Save draft" }).click();
  await expect(other.getByTestId("save-draft-error")).toContainText("changed elsewhere");
  await expect(other.getByTestId("draft-text")).toHaveValue("Dave's version");
  await accessible(other, "concurrent edit");
});
