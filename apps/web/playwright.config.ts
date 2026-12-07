import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { defineConfig } from "@playwright/test";

const CONFIG_DIR = path.dirname(fileURLToPath(import.meta.url));

function resolvePythonExecutable(): string {
  if (process.env.ANVIL_E2E_PYTHON) {
    return process.env.ANVIL_E2E_PYTHON;
  }
  const repoVenv = path.resolve(CONFIG_DIR, "../../bin/.venv/bin/python3");
  if (fs.existsSync(repoVenv)) {
    return repoVenv;
  }
  return "uv run --quiet --project ../../bin python3";
}

function resolveChromiumExecutable(): string | undefined {
  if (process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH) {
    return process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH;
  }
  const cacheDirs = [
    path.join(os.homedir(), ".cache", "ms-playwright"),
    path.join(os.homedir(), "Library", "Caches", "ms-playwright"),
  ];
  for (const cacheDir of cacheDirs) {
    if (!fs.existsSync(cacheDir)) {
      continue;
    }
    const entries = fs.readdirSync(cacheDir).sort().reverse();
    for (const entry of entries) {
      if (!entry.startsWith("chromium_headless_shell-")) {
        continue;
      }
      const candidates = [
        path.join(cacheDir, entry, "chrome-headless-shell-linux64", "chrome-headless-shell"),
        path.join(cacheDir, entry, "chrome-headless-shell-mac-arm64", "chrome-headless-shell"),
        path.join(cacheDir, entry, "chrome-headless-shell-mac-x64", "chrome-headless-shell"),
      ];
      for (const candidate of candidates) {
        if (fs.existsSync(candidate)) {
          return candidate;
        }
      }
    }
  }
  return undefined;
}

const port = Number(process.env.ANVIL_E2E_PORT ?? "18781");
const baseURL = process.env.ANVIL_E2E_BASE_URL ?? `http://127.0.0.1:${port}`;
const chromiumPath = resolveChromiumExecutable();
const pythonCmd = resolvePythonExecutable();

export default defineConfig({
  testDir: "./e2e",
  timeout: 30_000,
  expect: {
    timeout: 10_000,
  },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [["list"]],
  use: {
    baseURL,
    viewport: { width: 1440, height: 900 },
    screenshot: "only-on-failure",
    trace: "retain-on-failure",
    launchOptions: chromiumPath ? { executablePath: chromiumPath } : undefined,
  },
  webServer: process.env.ANVIL_E2E_BASE_URL
    ? undefined
    : {
        command: `${pythonCmd} e2e/fixture_server.py --port ${port}`,
        url: `${baseURL}/api/v2/catalog`,
        reuseExistingServer: false,
        timeout: 45_000,
      },
});
