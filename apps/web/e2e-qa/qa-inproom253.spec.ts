import { expect, test } from "@playwright/test";

for (const mode of ["problem", "empty"]) {
  test(`QA253 failed current-settings read (${mode}) sends no write and preserves retention`, async ({ browser, request }) => {
    const token = await request.post("http://localhost:18080/realms/inproom/protocol/openid-connect/token", {
      form: { grant_type: "password", client_id: "inproom-dev-cli", username: "alice", password: "alice-local" },
    });
    const headers = { Authorization: `Bearer ${(await token.json()).access_token}` };
    const api = "http://localhost:8000";
    const proxy = "http://localhost:18095";
    const run = `${Date.now().toString(36)}${mode[0]}`;
    const ws = await request.post(`${api}/v1/workspaces`, { headers, data: { slug: `qa253-${run}`, name: "QA253" } });
    expect(ws.status()).toBe(201);
    const project = await request.post(`${api}/v1/workspaces/${(await ws.json()).id}/projects`, {
      headers, data: { key: `Q${run.slice(-8).toUpperCase()}`, name: "QA retention protection" },
    });
    expect(project.status()).toBe(201);
    const id = (await project.json()).id;
    const path = `/v1/projects/${id}/settings`;
    const retention = { keep_revisions: 77, superseded_days: 700, deleted_days: 300 };
    const initial = await request.put(`${api}${path}`, { headers: { ...headers, "If-Match": '"1"' },
      data: { settings: { model_regions: ["eu"], sources: { retention } } } });
    expect(initial.status()).toBe(200);
    const before = await initial.json();
    const page = await (await browser.newContext()).newPage();
    await page.goto(`/projects/${id}/settings`);
    await page.locator("#username").fill("alice");
    await page.locator("#password").fill("alice-local");
    await page.locator("#kc-login").click();
    const form = page.getByTestId("settings-form");
    await form.getByLabel("Write mode").selectOption("draft_only");
    await request.put(`${proxy}/_qa/control`, { data: { target: path, mode } });
    await form.getByRole("button", { name: "Save settings" }).click();
    await expect(page.getByTestId("settings-error")).toContainText("Nothing was saved");
    const counts = await (await request.get(`${proxy}/_qa/status`)).json();
    expect(counts.gets).toBe(1);
    expect(counts.puts).toBe(0);
    const unchanged = await (await request.get(`${api}${path}`, { headers })).json();
    expect(unchanged).toEqual(before);
    await page.screenshot({ path: `../../build/qa-39-253/screenshots/qa253-${mode}-read-error.png`, fullPage: true });
    // The one-shot fault is gone: a deliberate retry succeeds and still preserves the hidden settings.
    await form.getByLabel("Write mode").selectOption("draft_only");
    await form.getByRole("button", { name: "Save settings" }).click();
    await expect(page.getByTestId("settings-success")).toContainText("Saved settings version 3");
    const saved = await (await request.get(`${api}${path}`, { headers })).json();
    expect(saved.settings.sources.retention).toEqual(retention);
    expect(saved.settings.model_regions).toEqual(["eu"]);
    expect(saved.settings.write_mode).toBe("draft_only");
    await page.close();
  });
}
