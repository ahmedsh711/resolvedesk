import { execSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { defineConfig, devices } from "@playwright/test";

const API_PORT = process.env.RESOLVEDESK_E2E_API_PORT ?? "18000";
const WEB_PORT = process.env.RESOLVEDESK_E2E_WEB_PORT ?? "13000";
const API_URL = `http://127.0.0.1:${API_PORT}`;
const WEB_URL = `http://127.0.0.1:${WEB_PORT}`;
const webDir = __dirname;
const repoRoot = path.resolve(webDir, "..", "..");
const e2eDbPath = path.join(os.tmpdir(), "resolvedesk-e2e.sqlite3");
const e2eDbUrl = `sqlite:///${e2eDbPath.replace(/\\/g, "/")}`;

const isMainRunner =
  process.env.TEST_WORKER_INDEX === undefined &&
  process.env.RESOLVEDESK_E2E_PREPARED !== "1";
const isListOnly = process.argv.includes("--list");

if (isMainRunner && !isListOnly) {
  for (const suffix of ["", "-wal", "-shm"]) {
    fs.rmSync(`${e2eDbPath}${suffix}`, { force: true });
  }
  execSync("npx next build", {
    cwd: webDir,
    stdio: "inherit",
    env: {
      ...process.env,
      NEXT_PUBLIC_LOCAL_AUTH: "1",
      NEXT_PUBLIC_API_BASE_URL: API_URL,
    },
  });
  process.env.RESOLVEDESK_E2E_PREPARED = "1";
}

export default defineConfig({
  testDir: "./e2e",
  fullyParallel: false,
  forbidOnly: Boolean(process.env.CI),
  retries: 0,
  workers: 1,
  timeout: 60_000,
  expect: {
    timeout: 15_000,
  },
  reporter: [["list"]],
  use: {
    baseURL: WEB_URL,
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
  ],
  webServer: [
    {
      command: `uv run --no-sync uvicorn --factory resolvedesk_api.server:create_app_from_env --host 127.0.0.1 --port ${API_PORT}`,
      cwd: repoRoot,
      url: `${API_URL}/health`,
      reuseExistingServer: false,
      timeout: 60_000,
      env: {
        ...process.env,
        DATABASE_URL: e2eDbUrl,
        RESOLVEDESK_LOCAL_AUTH: "1",
        RESOLVEDESK_SEED_DEMO: "1",
        RESOLVEDESK_MODEL_MODE: "demo",
        RESOLVEDESK_CORS_ORIGINS: `${WEB_URL},http://localhost:${WEB_PORT}`,
        RESOLVEDESK_MAX_DAILY_REQUESTS: "500",
      },
    },
    {
      command: `uv run --no-sync --project ../.. python -m http.server ${WEB_PORT} --bind 127.0.0.1 --directory out`,
      cwd: webDir,
      url: WEB_URL,
      reuseExistingServer: false,
      timeout: 60_000,
    },
  ],
});
