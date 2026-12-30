// Browser test of the composed stack (./dev e2e-ui, see tests/e2e/README.md). It runs in the
// official Playwright image, on the test network, against the app (http, port 8080).
import { defineConfig, devices } from "@playwright/test";

export default defineConfig({
  testDir: ".",
  // Results stay out of the repository (the runner mounts it at its host path).
  outputDir: "/tmp/fw-e2e-ui-results",
  reporter: [["list"]],
  workers: 1,
  retries: 0,
  // Setup, sign-in, enrolment of a real agent, definition reads; TOTP codes may need a wait for
  // a fresh step.
  timeout: 10 * 60_000,
  expect: { timeout: 15_000 },
  use: {
    actionTimeout: 30_000, // else a missing control uses up the whole test
    baseURL: process.env.FW_BASE_URL ?? "http://central.example.test:8080",
    locale: "en-GB",
    timezoneId: "UTC",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
});
