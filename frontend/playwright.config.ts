import { defineConfig, devices } from "@playwright/test";

// Runs against a running stack: the Compose edge in CI (E2E_BASE_URL=http://localhost:8080).
// E2E_CHROME_PATH lets it use an installed Chrome instead of Playwright's download.
const executablePath = process.env.E2E_CHROME_PATH;

export default defineConfig({
  testDir: "./e2e",
  timeout: 120_000,
  expect: { timeout: 60_000 },
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? [["list"], ["json", { outputFile: "test-results/results.json" }]] : "list",
  use: {
    baseURL: process.env.E2E_BASE_URL ?? "http://localhost:8080",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  projects: [
    {
      name: "chromium",
      use: {
        ...devices["Desktop Chrome"],
        ...(executablePath ? { launchOptions: { executablePath, args: ["--no-sandbox"] } } : {}),
      },
    },
  ],
});
