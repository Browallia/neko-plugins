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
route("inspect", "GET", slot + "/diff", { path: text }, ["path"], "Inspect a slot file diff.");
route("close", "PATCH", room + "/state", revision, ["expected_revision"], "Archive this project.");
route("messages", "GET", room + "/messages", { cursor: integer, limit: integer });
route("message", "POST", room + "/messages", send, ["text", "request_id"]);
route("steer", "POST", slot + "/steer", send, ["text", "request_id"]);
route("by_thread", "GET", "/by-thread/:thread_id");
route("desktop_sidebar", "GET", "/desktop-sidebar");
route("candidates", "GET", "/codex-candidates");
route("import", "POST", "/codex-import", { squad_ids: array(text), only_live: { type: "boolean" }, include_archived_as_archived: { type: "boolean" } });
route("sync", "POST", "/codex-sync", { squad_ids: array(text) });
route("delete", "DELETE", room, {}, [], "Remove the Neko project record only after explicit authorization.");

const failure = message => ({ isError: true, content: [{ type: "text", text: message }] });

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
  const base = new URL(process.env.NEKO_AGENT_URL || "http://127.0.0.1:8000");
  if (!["127.0.0.1", "localhost", "[::1]"].includes(base.hostname) ||
      !["http:", "https:"].includes(base.protocol) || base.username || base.password ||
      base.pathname !== "/" || base.search || base.hash) return failure("Invalid Neko origin");
  const url = new URL("/api/plugins/neko-plugin-dev-projects/api/projects" + endpoint, base);
  const headers = { "Content-Type": "application/json" };
  const token = process.env.NEKO_AGENT_TOKEN || process.env.PERSONAL_AGENT_TOKEN || process.env.AGENT_TOKEN;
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
