// The backup of Portainer's configuration in Settings with invented data
// (portainer-backup-shots.ts), without a central: like migration-shots.config.ts. Not part of
// ./dev e2e-ui.
import { defineConfig, devices } from "@playwright/test";

export default defineConfig({
  testDir: ".",
  testMatch: "portainer-backup-shots.ts",
  outputDir: "/tmp/fw-portainer-backup-shots-results",
  reporter: [["list"]],
  workers: 1,
  retries: 0,
  timeout: 120_000,
  expect: { timeout: 10_000 },
  use: { ...devices["Desktop Chrome"], timezoneId: "Europe/Rome", reducedMotion: "reduce" } as object,
  projects: [{ name: "chromium" }],
});
