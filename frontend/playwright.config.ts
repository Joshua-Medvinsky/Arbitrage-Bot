import { defineConfig, devices } from "@playwright/test";

// Run by tests/e2e/test_dashboard.py (scenario 9), which starts `arbbot api` on a scenario database and
// passes the URL and the values the dashboard must show through the environment.
export default defineConfig({
  testDir: "e2e",
  timeout: 30_000,
  retries: 0,
  reporter: [["list"]],
  use: { baseURL: process.env.DASHBOARD_URL, trace: "off" },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
});
