const { defineConfig } = require("@playwright/test");

const baseURL = "http://127.0.0.1:8765";
const fixture = process.env.E2E_BROWSER_FIXTURE;
if (fixture && !["daily", "capacity", "empty"].includes(fixture)) {
  throw new Error("E2E_BROWSER_FIXTURE must be daily, capacity, or empty.");
}

module.exports = defineConfig({
  testDir: "./tests/e2e",
  outputDir: ".e2e/test-results",
  fullyParallel: false,
  retries: process.env.CI ? 2 : 0,
  reporter: process.env.CI ? [["line"], ["html", { open: "never" }]] : "line",
  use: {
    baseURL,
    channel: process.env.PLAYWRIGHT_CHANNEL || "chrome",
    screenshot: "only-on-failure",
    trace: "retain-on-failure",
    video: "retain-on-failure",
  },
  webServer: {
    command: fixture ? `./scripts/start_e2e_server.sh --fixture ${fixture}` : "./scripts/start_e2e_server.sh",
    url: `${baseURL}/health/ready/`,
    reuseExistingServer: false,
    timeout: 120_000,
    gracefulShutdown: { signal: "SIGTERM", timeout: 5000 },
  },
});
