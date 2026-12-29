import { readFileSync } from "node:fs";
import { createInterface } from "node:readline";
import { resolveLocalNekoEndpoint } from "./local_endpoint.mjs";

// The optional desktop client uses the same schemas as Neko, never a second task API.
const manifest = JSON.parse(readFileSync(new URL("./plugin.json", import.meta.url), "utf8"));
const routes = {
  create_project: ["POST", ""],
  list_projects: ["GET", ""],
  inspect_project: ["GET", "/:project_id"],
  send_project_message: ["POST", "/:project_id/messages"],
  control_project: ["PATCH", "/:project_id"],
  update_project: ["PATCH", "/:project_id"],
  follow_git: ["POST", "/:project_id/watch-external"],
};
const tools = new Map(manifest.tools.filter(({ name }) => Object.hasOwn(routes, name)).map(({ name, description, parameters }) => {
  const [method, path] = routes[name];
  // The desktop client has no active project-owner turn to continue.
  if (name === "follow_git") delete parameters.properties.continue_work;
  const tool = { name, description, inputSchema: parameters };
  return [name, { tool, method, path, ids: path ? ["project_id"] : [] }];
}));

const failure = message => ({ isError: true, content: [{ type: "text", text: message }] });

function summary({ id, title, revision, status, summary, next_step, blocker, updated_at, stale, tasks }) {
  return { id, title, revision, status, summary, next_step, blocker, updated_at, stale,
    task_count: stale ? undefined : tasks.length };
}

function toolOutput(name, data) {
  if (name === "send_project_message" || name === "follow_git") return data;
  if (name === "list_projects") return { items: data.items.map(summary) };
  if (name !== "inspect_project") return summary(data);
  if (data.section || data.repositories || data.codex_session_id) return data;
  const tasks = data.tasks.slice(0, 20).map(({ id, title, status, delivery_status, attempt }) =>
    ({ id, title, status, delivery_status, attempt }));
  return { ...data, tasks, task_count: data.stale ? undefined : data.tasks.length };
}

async function call(spec, args) {
  let { method, ids, tool, path } = spec;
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
  if (tool.name === "follow_git") {
    if (!["add", "remove", "list"].includes(body.action)) return failure("Invalid action");
    if (body.action === "list") {
      method = "GET";
      endpoint = endpoint.replace("/watch-external", "/external-watches");
    }
    if (body.action === "remove") endpoint = endpoint.replace("/watch-external", "/unwatch-external");
    delete body.action;
  }
  const endpointConfig = resolveLocalNekoEndpoint();
  if (!endpointConfig) return failure("Configure a valid loopback Neko origin");
  const { base, token } = endpointConfig;
  const url = new URL("/api/plugins/neko-plugin-dev-projects/api/projects" + endpoint, base);
  const headers = { "Content-Type": "application/json" };
  if (token) headers.Authorization = "Bearer " + token;
  const options = { method, headers, redirect: "error", signal: AbortSignal.timeout(90000) };
  if (method === "GET") url.search = new URLSearchParams(body);
  else options.body = JSON.stringify(body);
  const response = await fetch(url, options);
  if (!response.ok) return failure("Neko HTTP " + response.status);
  const data = toolOutput(tool.name, await response.json());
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
      capabilities: { tools: {} }, serverInfo: { name: manifest.id, version: manifest.version } } });
  } else if (method === "ping") reply(id, { result: {} });
  else if (method === "tools/list") reply(id, { result: { tools: [...tools.values()].map(s => s.tool) } });
  else if (method === "tools/call" && tools.has(params?.name)) {
    try { reply(id, { result: await call(tools.get(params.name), params.arguments ?? {}) }); }
    catch { reply(id, { result: failure("Neko request failed") }); }
  } else reply(id, { error: { code: method === "tools/call" ? -32602 : -32601, message: "Unknown tool or method" } });
}
