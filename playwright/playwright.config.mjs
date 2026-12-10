// Settings for the admin's hidden browser tests. The app is already running; tests reach it
// through baseURL (APP_URL), so page.goto("/") opens the candidate's home page.
import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: process.env.AIWS_TESTS_DIR,
  testMatch: /.*\.(spec|test)\.(m?[jt]sx?)$/,
  outputDir: "/tmp/pw-results",
  timeout: 30_000,
  expect: { timeout: 5_000 },
  retries: 0,
  workers: 2,
  reporter: [["list"], ["junit", { outputFile: process.env.AIWS_JUNIT }]],
  use: {
    baseURL: process.env.APP_URL,
    headless: true,
    trace: "off",
    screenshot: "off",
    video: "off",
    launchOptions: { args: ["--disable-dev-shm-usage"] },
  },
  projects: [{ name: "chromium", use: { browserName: "chromium" } }],
});
