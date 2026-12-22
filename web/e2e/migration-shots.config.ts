// The migration screens with invented data (migration-shots.ts), without a central: the built web
// app is served from dist/ and every API answer is mocked. Not part of ./dev e2e-ui.
import { defineConfig, devices } from "@playwright/test";

export default defineConfig({
  testDir: ".",
  testMatch: "migration-shots.ts",
  outputDir: "/tmp/fw-migration-shots-results",
  reporter: [["list"]],
  workers: 1,
  retries: 0,
  timeout: 120_000,
  expect: { timeout: 10_000 },
  use: { ...devices["Desktop Chrome"], timezoneId: "Europe/Rome", reducedMotion: "reduce" } as object,
  projects: [{ name: "chromium" }],
});
