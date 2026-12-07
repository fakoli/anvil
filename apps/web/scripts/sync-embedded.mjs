import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const WEB_ROOT = path.resolve(__dirname, "..");
const REPO_ROOT = path.resolve(WEB_ROOT, "../..");
const DIST_DIR = path.join(WEB_ROOT, "dist");
const DIST_INDEX = path.join(DIST_DIR, "index.html");
const DIST_ASSETS = path.join(DIST_DIR, "assets");
const EMBED_DIR = path.join(REPO_ROOT, "bin/src/anvil/_data/web");
const EMBED_INDEX = path.join(EMBED_DIR, "index.html");
const EMBED_ASSETS = path.join(EMBED_DIR, "assets");

const SAFE_ASSET_RE = /^[A-Za-z0-9._-]+\.(js|css|svg|png|woff2)$/;

function assertRealRegularFile(filePath) {
  const stat = fs.lstatSync(filePath);
  if (stat.isSymbolicLink() || !stat.isFile()) {
    throw new Error(`Refusing non-regular file or symlink: ${filePath}`);
  }
}

function main() {
  if (!fs.existsSync(DIST_INDEX)) {
    throw new Error(`Missing built SPA entrypoint: ${DIST_INDEX}`);
  }
  assertRealRegularFile(DIST_INDEX);
  const indexHtml = fs.readFileSync(DIST_INDEX, "utf8");
  if (!indexHtml.includes("<title>Anvil State · Work board</title>")) {
    throw new Error("Built index.html must contain canonical title '<title>Anvil State · Work board</title>'.");
  }
  if (/<script\b(?![^>]*\bsrc=)[^>]*>/i.test(indexHtml)) {
    throw new Error("Built index.html violates strict CSP: inline <script> detected.");
  }
  if (/https?:\/\//i.test(indexHtml)) {
    throw new Error("Built index.html must not reference external http(s) URLs.");
  }
  if (!fs.existsSync(DIST_ASSETS) || !fs.statSync(DIST_ASSETS).isDirectory()) {
    throw new Error(`Missing built assets directory: ${DIST_ASSETS}`);
  }

  const distEntries = fs.readdirSync(DIST_ASSETS).sort();
  if (distEntries.length === 0) {
    throw new Error("No compiled assets found in dist/assets.");
  }
  for (const name of distEntries) {
    if (!SAFE_ASSET_RE.test(name) || name.includes("..")) {
      throw new Error(`Refusing unexpected asset filename: ${name}`);
    }
    assertRealRegularFile(path.join(DIST_ASSETS, name));
  }

  fs.mkdirSync(EMBED_DIR, { recursive: true });
  fs.mkdirSync(EMBED_ASSETS, { recursive: true });

  // Clean stale hashed asset files cleanly before copying current build outputs.
  for (const existing of fs.readdirSync(EMBED_ASSETS)) {
    fs.rmSync(path.join(EMBED_ASSETS, existing), { recursive: true, force: true });
  }

  fs.writeFileSync(EMBED_INDEX, indexHtml, "utf8");
  for (const name of distEntries) {
    fs.copyFileSync(path.join(DIST_ASSETS, name), path.join(EMBED_ASSETS, name));
  }

  console.log(
    `Synced embedded web SPA (${distEntries.length} asset(s)) to bin/src/anvil/_data/web/.`,
  );
}

main();
