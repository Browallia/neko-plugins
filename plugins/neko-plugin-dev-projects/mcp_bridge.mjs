import { lstatSync, readFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { createInterface } from "node:readline";

const text = { type: "string" };
const integer = { type: "integer" };
const object = { type: "object" };
const array = items => ({ type: "array", items });
const revision = { expected_revision: integer };
const send = {
  text, request_id: { type: "string", format: "uuid" }, mode: text,
  reply_to: integer, quoted_role: text, quoted_text: text,
};
const room = "/:project_id";
const slot = room + "/slots/:slot_id";
const tools = new Map();

function route(name, method, path, fields = {}, required = [], description = name) {
  const ids = [...path.matchAll(/:(\w+)/g)].map(match => match[1]);
  const properties = { ...Object.fromEntries(ids.map(id => [id, text])), ...fields };
  const inputSchema = { type: "object", properties, required: [...ids, ...required], additionalProperties: false };
  const tool = { name: "neko_projects.squad_" + name, description, inputSchema };
  tools.set(tool.name, { tool, method, path, ids });
}

route("list", "GET", "", { include_archived: { type: "boolean" } });
route("init", "POST", "", {
  title: text, repo_path: text, slug: text, default_branch: text, intent: text,
  invariants: array(text), contracts: array(text), criteria: array(object),
  watch_level: { enum: ["off", "decisions", "milestones"] }, origin_message_id: integer,
  anchor_thread_id: text, anchor_provider: text, anchor_model: text,
}, ["title", "repo_path"], "Create a Neko project. Criteria contain id and text.");
route("status", "GET", room, {}, [], "Read project state, revision and slots.");
route("state", "PATCH", room + "/state", {
  ...revision, patch: object, resolve_gate: object, archive: { type: "boolean" },
  accept_slots: array(text), verify_criteria: array(text), retire_slots: array(text),
}, ["expected_revision"], "Update project state or resolve a gate at the observed revision.");
route("dispatch", "POST", room + "/slots", { ...revision, slots: array(object) },
  ["expected_revision", "slots"], "Dispatch slots with slot_id, task, criteria_ids and touches.");
route("integrate", "POST", slot + "/integrate", { ...revision, verify_criteria: array(text) }, ["expected_revision"]);
route(
  "watch_external",
  "POST",
  room + "/watch-external",
  { urls: array(text), intent: { enum: ["own_pr", "delegate", "dependency", "mention_only"] } },
  ["urls"],
  "Bind GitLab/GitHub Issue or MR/PR URLs to this project. Omit intent to infer it from the author and object type.",
);
route(
  "unwatch_external",
  "POST",
  room + "/unwatch-external",
  { urls: array(text) },
  ["urls"],
  "Ignore/unbind unrelated external GitLab/GitHub Issue or MR/PR URLs from this project.",
);
route("inspect", "GET", slot + "/diff", { path: text }, ["path"], "Inspect a slot file diff.");
route("close", "PATCH", room + "/state", revision, ["expected_revision"], "Archive this project.");
route("messages", "GET", room + "/messages", { cursor: integer, limit: integer });
route("message", "POST", room + "/messages", send, ["text", "request_id"]);
route("steer", "POST", slot + "/steer", send, ["text", "request_id"]);
route("by_thread", "GET", "/by-thread/:thread_id");
route("desktop_sidebar", "GET", "/desktop-sidebar");
route("candidates", "GET", "/codex-candidates");
route("import", "POST", "/codex-import", {
  squad_ids: array(text),
  thread_ids: array(text),
  only_live: { type: "boolean" },
  include_archived_as_archived: { type: "boolean" },
});
route("sync", "POST", "/codex-sync", { squad_ids: array(text) });
route("delete", "DELETE", room, {}, [], "Remove the Neko project record only after explicit authorization.");

const failure = message => ({ isError: true, content: [{ type: "text", text: message }] });

function readOwnedFile(filePath, maxBytes = 65536) {
  try {
    const st = lstatSync(filePath);
    if (!st.isFile() || st.isSymbolicLink() || st.size > maxBytes) return null;
    if (typeof process.getuid === "function" && st.uid !== process.getuid()) return null;
    return readFileSync(filePath, "utf8");
  } catch {
    return null;
  }
}

function parseEnvToken(raw) {
  let fallbackToken = "";
  for (const line of raw.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;
    const eq = trimmed.indexOf("=");
    if (eq <= 0) continue;
    const key = trimmed.slice(0, eq).trim();
    if (key !== "PERSONAL_AGENT_TOKEN" && key !== "AGENT_TOKEN") continue;
    let val = trimmed.slice(eq + 1).trim();
    if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) {
      val = val.slice(1, -1);
    }
    if (key === "PERSONAL_AGENT_TOKEN" && val) return val;
    if (key === "AGENT_TOKEN" && val) fallbackToken = val;
  }
  return fallbackToken;
}

function resolveLocalNekoEndpoint() {
  const explicitUrl = process.env.NEKO_AGENT_URL?.trim();
  const explicitToken = (process.env.NEKO_AGENT_TOKEN || process.env.PERSONAL_AGENT_TOKEN || process.env.AGENT_TOKEN || "").trim();
  if (explicitUrl) return { url: explicitUrl, token: explicitToken };
  const homeDir = process.env.PERSONAL_AGENT_HOME?.trim() || process.env.AGENT_HOME?.trim()
    || path.join(process.env.HOME?.trim() || os.homedir(), ".myagent");
  const serverRaw = readOwnedFile(path.join(homeDir, "runtime", "server.json"), 16384);
  if (serverRaw) {
    try {
      const server = JSON.parse(serverRaw);
      const port = server?.port;
      if (Number.isInteger(port) && port >= 1 && port <= 65535) {
        const rawHost = String(server.host || "127.0.0.1");
        const host = rawHost === "0.0.0.0" ? "127.0.0.1" : rawHost === "::" ? "[::1]" : rawHost.includes(":") && !rawHost.startsWith("[") ? `[${rawHost}]` : rawHost;
        let token = explicitToken;
        if (!token && typeof server.project_root === "string" && path.isAbsolute(server.project_root)) {
          const envRaw = readOwnedFile(path.join(server.project_root, ".env"));
          if (envRaw) token = parseEnvToken(envRaw);
        }
        return { url: `http://${host}:${port}`, token };
      }
    } catch {}
  }
  return { url: "http://127.0.0.1:8000", token: explicitToken };
}

async function call(spec, args) {
  const { method, ids, tool, path } = spec;
  const { properties, required } = tool.inputSchema;
  if (!args || typeof args !== "object" || Array.isArray(args) ||
      required.some(key => !Object.hasOwn(args, key)) ||
      Object.keys(args).some(key => !Object.hasOwn(properties, key))) return failure("Invalid arguments");
  const body = { ...args };
  let endpoint = path;
  for (const id of ids) {
    if (typeof body[id] !== "string" || !/^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$/.test(body[id])) return failure("Invalid ID");
    endpoint = endpoint.replace(":" + id, body[id]);
    delete body[id];
  }
  if (tool.name === "neko_projects.squad_close") body.archive = true;
  const resolved = resolveLocalNekoEndpoint();
  const base = new URL(resolved.url);
  if (!["127.0.0.1", "localhost", "[::1]"].includes(base.hostname) ||
      !["http:", "https:"].includes(base.protocol) || base.username || base.password ||
      base.pathname !== "/" || base.search || base.hash) return failure("Invalid Neko origin");
  const url = new URL("/api/plugins/neko-plugin-dev-projects/api/projects" + endpoint, base);
  const headers = { "Content-Type": "application/json" };
  const token = resolved.token;
  if (token) headers.Authorization = "Bearer " + token;
  const options = { method, headers, redirect: "error", signal: AbortSignal.timeout(90000) };
  if (method === "GET") url.search = new URLSearchParams(body);
  else if (method !== "DELETE") options.body = JSON.stringify(body);
  const response = await fetch(url, options);
  if (!response.ok) return failure("Neko HTTP " + response.status);
  const data = response.status === 204 ? {} : await response.json();
  return { isError: false, content: [{ type: "text", text: JSON.stringify(data) }], structuredContent: data };
}

const reply = (id, payload) => console.log(JSON.stringify({ jsonrpc: "2.0", id, ...payload }));
for await (const line of createInterface({ input: process.stdin })) {
  let request;
  try { request = JSON.parse(line); }
  catch { reply(null, { error: { code: -32700, message: "Parse error" } }); continue; }
  if (request?.id === undefined) continue;
  const { id, method, params } = request;
  if (method === "initialize") {
    reply(id, { result: { protocolVersion: params?.protocolVersion || "2025-06-18",
      capabilities: { tools: {} }, serverInfo: { name: "neko-plugin-dev-projects", version: "1.0.0" } } });
  } else if (method === "ping") reply(id, { result: {} });
  else if (method === "tools/list") reply(id, { result: { tools: [...tools.values()].map(s => s.tool) } });
  else if (method === "tools/call" && tools.has(params?.name)) {
    try { reply(id, { result: await call(tools.get(params.name), params.arguments ?? {}) }); }
    catch { reply(id, { result: failure("Neko request failed") }); }
  } else reply(id, { error: { code: method === "tools/call" ? -32602 : -32601, message: "Unknown tool or method" } });
}
