import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const WEB_ROOT = path.resolve(__dirname, "..");
const REPO_ROOT = path.resolve(WEB_ROOT, "..", "..");
const TOKENS_PATH = path.join(REPO_ROOT, "contracts", "design-tokens.json");
const OUT_PATH = path.join(WEB_ROOT, "src", "styles", "tokens.css");

function toKebab(key) {
  return key.replaceAll("_", "-");
}

function renderTokensCss(spec) {
  const lines = [
    "/* Generated from contracts/design-tokens.json — do not edit manually. */",
    "",
    ":root {",
  ];

  for (const [key, val] of Object.entries(spec.layout_px)) {
    const unit = key.endsWith("_percent") ? "%" : "px";
    lines.push(`  --layout-${toKebab(key)}: ${val}${unit};`);
  }
  for (const [key, val] of Object.entries(spec.spacing_px)) {
    lines.push(`  --space-${toKebab(key)}: ${val}px;`);
  }
  for (const [key, val] of Object.entries(spec.typography_px)) {
    lines.push(`  --text-${toKebab(key)}: ${val}px;`);
  }
  lines.push("}");

  for (const themeId of ["forge_dark", "drafting_table"]) {
    const theme = spec.themes[themeId];
    if (!theme) {
      throw new Error(`Missing required theme: ${themeId}`);
    }
    lines.push("");
    lines.push(`:root[data-theme="${themeId}"] {`);
    lines.push(`  color-scheme: ${theme.appearance};`);
    lines.push(`  --radius: ${theme.radius_px}px;`);
    for (const [fontKey, fontVal] of Object.entries(theme.fonts)) {
      lines.push(`  --font-${toKebab(fontKey)}: ${fontVal};`);
    }
    for (const [shadowKey, shadowVal] of Object.entries(theme.shadows)) {
      lines.push(`  --shadow-${toKebab(shadowKey)}: ${shadowVal};`);
    }
    for (const [colorKey, colorSpec] of Object.entries(theme.colors)) {
      lines.push(`  --${toKebab(colorKey)}: ${colorSpec.css};`);
    }
    lines.push("}");
  }

  return lines.join("\n") + "\n";
}

function atomicWriteUtf8(targetPath, content) {
  fs.mkdirSync(path.dirname(targetPath), { recursive: true });
  const tmpPath = `${targetPath}.${process.pid}.tmp`;
  fs.writeFileSync(tmpPath, content, { encoding: "utf8" });
  fs.renameSync(tmpPath, targetPath);
}

const raw = fs.readFileSync(TOKENS_PATH, "utf8");
const rendered = renderTokensCss(JSON.parse(raw));
const checkMode = process.argv.includes("--check");

if (checkMode) {
  if (!fs.existsSync(OUT_PATH)) {
    console.error(`Missing generated token CSS at ${path.relative(REPO_ROOT, OUT_PATH)}`);
    process.exit(1);
  }
  const existing = fs.readFileSync(OUT_PATH);
  if (!existing.equals(Buffer.from(rendered, "utf8"))) {
    console.error(`Stale generated token CSS at ${path.relative(REPO_ROOT, OUT_PATH)}; run npm run generate:tokens`);
    process.exit(1);
  }
  process.exit(0);
}

atomicWriteUtf8(OUT_PATH, rendered);
