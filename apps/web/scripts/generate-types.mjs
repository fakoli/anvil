import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const WEB_ROOT = path.resolve(__dirname, "..");
const REPO_ROOT = path.resolve(WEB_ROOT, "..", "..");
const OPENAPI_PATH = path.join(REPO_ROOT, "contracts", "api-v2.openapi.json");
const OUT_PATH = path.join(WEB_ROOT, "src", "api", "schema.generated.ts");

function formatPropKey(key) {
  return /^[A-Za-z_$][A-Za-z0-9_$]*$/.test(key) ? key : JSON.stringify(key);
}

function schemaToTs(schema, indent = "  ") {
  if (!schema || typeof schema !== "object") {
    return "unknown";
  }
  if (typeof schema.$ref === "string") {
    return schema.$ref.replace(/^#\/components\/schemas\//, "");
  }
  if (Object.hasOwn(schema, "const")) {
    return JSON.stringify(schema.const);
  }
  if (Array.isArray(schema.enum)) {
    return schema.enum.map((val) => JSON.stringify(val)).join(" | ");
  }
  for (const combinator of ["anyOf", "oneOf"]) {
    if (Array.isArray(schema[combinator])) {
      const members = [...new Set(schema[combinator].map((sub) => schemaToTs(sub, indent)))];
      return members.join(" | ");
    }
  }
  if (Array.isArray(schema.type)) {
    return [...new Set(schema.type.map((t) => schemaToTs({ ...schema, type: t }, indent)))].join(
      " | ",
    );
  }

  switch (schema.type) {
    case "null":
      return "null";
    case "boolean":
      return "boolean";
    case "integer":
    case "number":
      return "number";
    case "string":
      return "string";
    case "array": {
      const inner = schemaToTs(schema.items, indent);
      const wrapped = inner.includes("|") && !inner.startsWith("(") ? `(${inner})` : inner;
      return `${wrapped}[]`;
    }
    case "object": {
      const props = schema.properties ?? {};
      const propEntries = Object.entries(props);
      if (propEntries.length === 0) {
        if (schema.additionalProperties && typeof schema.additionalProperties === "object") {
          return `Record<string, ${schemaToTs(schema.additionalProperties, indent)}>`;
        }
        return "Record<string, unknown>";
      }
      const requiredSet = new Set(Array.isArray(schema.required) ? schema.required : []);
      const innerIndent = `${indent}  `;
      const fields = propEntries
        .sort(([a], [b]) => a.localeCompare(b))
        .map(([propName, propSchema]) => {
          const opt = requiredSet.has(propName) ? "" : "?";
          return `${innerIndent}${formatPropKey(propName)}${opt}: ${schemaToTs(propSchema, innerIndent)};`;
        });
      return `{\n${fields.join("\n")}\n${indent}}`;
    }
    default:
      return "unknown";
  }
}

function renderTypesTs(spec) {
  const schemas = spec.components?.schemas ?? {};
  const names = Object.keys(schemas).sort((a, b) => a.localeCompare(b));
  const serverUrl = spec.servers?.[0]?.url ?? "http://127.0.0.1:8780";

  const lines = [
    "/* Generated from contracts/api-v2.openapi.json — do not edit manually. */",
    "",
    `export const API_V2_DEFAULT_BASE_URL = ${JSON.stringify(serverUrl)} as const;`,
    `export const API_V2_VERSION = ${JSON.stringify(spec.info?.version ?? "2.0")} as const;`,
    "",
  ];

  for (const name of names) {
    const schema = schemas[name];
    const props = schema?.properties;
    if (schema?.type === "object" && props && Object.keys(props).length > 0 && !schema.anyOf && !schema.oneOf) {
      const requiredSet = new Set(Array.isArray(schema.required) ? schema.required : []);
      lines.push(`export interface ${name} {`);
      for (const [propName, propSchema] of Object.entries(props).sort(([a], [b]) => a.localeCompare(b))) {
        const opt = requiredSet.has(propName) ? "" : "?";
        lines.push(`  ${formatPropKey(propName)}${opt}: ${schemaToTs(propSchema, "  ")};`);
      }
      lines.push("}");
    } else {
      lines.push(`export type ${name} = ${schemaToTs(schema, "")};`);
    }
    lines.push("");
  }

  const confirmTaskSchema =
    spec.paths?.["/api/v2/repositories/{repository_id}/tasks/{prd_id}/{task_id}/confirm"]?.post
      ?.responses?.["200"]?.content?.["application/json"]?.schema;
  if (confirmTaskSchema) {
    lines.push(`export type ConfirmTaskActionOutcomeV2 = ${schemaToTs(confirmTaskSchema, "")};`);
    lines.push("");
  }

  return lines.join("\n");
}

function atomicWriteUtf8(targetPath, content) {
  fs.mkdirSync(path.dirname(targetPath), { recursive: true });
  const tmpPath = `${targetPath}.${process.pid}.tmp`;
  fs.writeFileSync(tmpPath, content, { encoding: "utf8" });
  fs.renameSync(tmpPath, targetPath);
}

const raw = fs.readFileSync(OPENAPI_PATH, "utf8");
const rendered = renderTypesTs(JSON.parse(raw));
const checkMode = process.argv.includes("--check");

if (checkMode) {
  if (!fs.existsSync(OUT_PATH)) {
    console.error(`Missing generated schema TS at ${path.relative(REPO_ROOT, OUT_PATH)}`);
    process.exit(1);
  }
  const existing = fs.readFileSync(OUT_PATH);
  if (!existing.equals(Buffer.from(rendered, "utf8"))) {
    console.error(`Stale generated schema TS at ${path.relative(REPO_ROOT, OUT_PATH)}; run npm run generate:types`);
    process.exit(1);
  }
  process.exit(0);
}

atomicWriteUtf8(OUT_PATH, rendered);
