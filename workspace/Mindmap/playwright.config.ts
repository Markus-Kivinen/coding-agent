import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: "e2e",
  timeout: 15_000,
  expect: { timeout: 3_000 },
  reporter: [["line"]],
  workers: 2,
  use: {
    baseURL: "http://localhost:5199",
    viewport: { width: 1280, height: 800 },
    browserName: "chromium",
  },
  webServer: {
    command: "npx vite --port 5199 --strictPort",
    url: "http://localhost:5199",
    reuseExistingServer: true,
    timeout: 30_000,
  },
});
