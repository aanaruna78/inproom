import base from "./playwright.config";

const servers = Array.isArray(base.webServer) ? base.webServer : base.webServer ? [base.webServer] : [];
const web = servers[servers.length - 1];
export default {
  ...base,
  // QA probes that put a recording proxy between the web app and the API (INPROOM-253). Run: make e2e-qa
  testDir: "./e2e-qa",
  webServer: [
    ...servers.slice(0, -1),
    {
      command: "python3 e2e-qa/settings_proxy.py",
      url: "http://localhost:18095/_qa/status",
      reuseExistingServer: false,
    },
    { ...web, command: "npm run start -- --port 3000", env: { ...web.env, INPROOM_API_URL: "http://localhost:18095" } },
  ],
};
