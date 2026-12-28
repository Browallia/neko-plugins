import { lstatSync, readFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { createInterface } from "node:readline";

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
  if (explicitUrl && explicitToken) return { url: explicitUrl, token: explicitToken };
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
        const url = `http://${host}:${port}`;
        if (explicitUrl && new URL(explicitUrl).href !== new URL(url).href) {
          return { url: explicitUrl, token: "" };
        }
        let token = explicitToken;
        if (!token && typeof server.project_root === "string" && path.isAbsolute(server.project_root)) {
          const envRaw = readOwnedFile(path.join(server.project_root, ".env"));
          if (envRaw) token = parseEnvToken(envRaw);
        }
        return { url, token };
      }
    } catch {}
  }
  return { url: explicitUrl || "http://127.0.0.1:8000", token: explicitToken };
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
  const local = resolveLocalNekoEndpoint();
  const base = new URL(local.url);
  if (!["127.0.0.1", "localhost", "[::1]"].includes(base.hostname) ||
      !["http:", "https:"].includes(base.protocol) || base.username || base.password ||
      base.pathname !== "/" || base.search || base.hash) return failure("Invalid Neko origin");
  const url = new URL("/api/plugins/neko-plugin-dev-projects/api/projects" + endpoint, base);
  const headers = { "Content-Type": "application/json" };
  const token = local.token;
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
