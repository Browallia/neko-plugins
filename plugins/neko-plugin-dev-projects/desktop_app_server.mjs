#!/usr/bin/env node
// A stdio transport only. The host owns engine discovery, credentials and history.
import { spawn } from "node:child_process";
import { randomUUID } from "node:crypto";
import { accessSync, constants, lstatSync, readFileSync, realpathSync, statSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { createInterface } from "node:readline";
import { Readable } from "node:stream";

const args = process.argv.slice(2);
const env = process.env;
const local = url => ["http:", "https:"].includes(url.protocol) &&
  ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname) &&
  !url.username && !url.password && !url.search && !url.hash;
const external = value => typeof value === "string" && value.startsWith("neko/");
const copilotPrefix = "neko/codex-copilot/";
const isCopilot = value => typeof value === "string" && value.startsWith(copilotPrefix);
const owned = id => typeof id === "string" && /^neko-[0-9a-f-]{36}$/.test(id);
const encode = value => JSON.stringify(value) + "\n";
const send = value => process.stdout.write(encode(value));
const notify = (method, params) => send({ method, params });
const reply = (request, payload) => send({
  ...(request.jsonrpc ? { jsonrpc: request.jsonrpc } : {}), id: request.id, ...payload,
});
class BridgeError extends Error {}

function binary() {
  const self = realpathSync(import.meta.filename);
  const candidates = [env.NEKO_REAL_CODEX_BIN,
    ...(env.PATH ?? "").split(path.delimiter).filter(Boolean).map(dir => path.join(dir, "codex")),
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"];
  for (const file of candidates.filter(Boolean)) {
    try {
      accessSync(file, constants.X_OK);
      if (statSync(file).isFile() && realpathSync(file) !== self) return file;
    } catch {}
  }
  throw new BridgeError("找不到原生 Codex，请配置 NEKO_REAL_CODEX_BIN");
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
  const explicitUrl = env.NEKO_AGENT_URL?.trim();
  const explicitToken = (env.NEKO_AGENT_TOKEN || env.PERSONAL_AGENT_TOKEN || env.AGENT_TOKEN || "").trim();
  if (explicitUrl) return { url: explicitUrl, token: explicitToken };
  const homeDir = env.PERSONAL_AGENT_HOME?.trim() || env.AGENT_HOME?.trim()
    || path.join(env.HOME?.trim() || os.homedir(), ".myagent");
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

async function request(endpoint, body, signal = AbortSignal.timeout(2000)) {
  const resolved = resolveLocalNekoEndpoint();
  const base = new URL(resolved.url);
  if (!local(base) || base.pathname !== "/") throw new BridgeError("Neko 地址必须为本机回环源");
  const token = resolved.token;
  const headers = token ? { Authorization: "Bearer " + token } : {};
  const url = new URL("/api/plugins/neko-plugin-dev-projects/api/projects/desktop-" + endpoint, base);
  const response = await fetch(url, {
    method: body ? "POST" : "GET", signal, redirect: "error",
    headers: { ...headers, "Content-Type": "application/json" },
    body: body && JSON.stringify(body),
  });
  if (!response.ok) {
    await response.body?.cancel();
    throw new BridgeError(`Neko 请求失败 (HTTP ${response.status})`);
  }
  return response;
}
const api = async (endpoint, body) => (await request(endpoint, body)).json();

function providerArgs(provider) {
  if (provider?.name !== "codex-copilot") return [];
  const base = new URL(provider.base_url);
  if (!local(base)) return [];
  // Register a provider definition only. Never change the default model or catalog.
  const fields = { name: provider.name, base_url: provider.base_url, wire_api: "responses",
    requires_openai_auth: false };
  if (provider.http_headers?.["X-Codex-Copilot-Surface"] === "codex")
    fields["http_headers.X-Codex-Copilot-Surface"] = "codex";
  return Object.entries(fields).flatMap(([key, value]) =>
    ["-c", "model_providers.codex-copilot." + key + "=" + JSON.stringify(value)]);
}

function models(catalog) {
  return catalog.models.map(({ id, efforts, display_name, description, input_modalities, default_effort }) => {
    const [, engine, ...name] = id.split("/");
    const levels = efforts.length ? efforts : ["none"];
    const preferred = default_effort && levels.includes(default_effort) ? default_effort
      : levels.includes("medium") ? "medium" : levels[0];
    return {
      id, model: id,
      displayName: display_name || (engine + " · " + name.join("/")),
      description: description || ("Neko · " + engine),
      hidden: false, isDefault: false,
      inputModalities: Array.isArray(input_modalities) && input_modalities.length ? input_modalities : ["text"],
      supportsPersonality: false,
      defaultReasoningEffort: preferred,
      supportedReasoningEfforts: levels.map(reasoningEffort => ({ reasoningEffort, description: reasoningEffort })),
      upgrade: null, availabilityNux: null,
    };
  });
}

const userItem = (id, text) => ({ id: id + "-user", type: "userMessage",
  content: [{ type: "text", text, text_elements: [] }] });
const agentItem = (id, text) => ({ id: id + "-agent", type: "agentMessage", text, phase: "final_answer" });
const failed = () => ({ message: "Neko 引擎执行失败或连接中断，请检查会话记录。", additionalDetails: null, codexErrorInfo: null });
function thread(row) {
  const turns = (row.turns ?? []).map(({ id, prompt, answer, status }) => ({
    id, status, error: status === "failed" ? failed() : null,
    items: [userItem(id, prompt), ...(answer ? [agentItem(id, answer)] : [])],
  }));
  return {
    id: row.id, sessionId: row.id, preview: row.preview, name: row.preview || row.model,
    model: row.model, modelProvider: "neko:" + row.model.split("/")[1], cwd: row.cwd,
    createdAt: row.created_at, updatedAt: row.updated_at, recencyAt: row.updated_at,
    ephemeral: false, source: "appServer", threadSource: "user", originator: "neko", cliVersion: "1.0.0",
    path: null, gitInfo: null, agentNickname: null, agentRole: null, parentThreadId: null,
    forkedFromId: null, canAcceptDirectInput: true, historyMode: "legacy", environments: [],
    status: turns.at(-1)?.status === "inProgress" ? { type: "active", activeFlags: [] } : { type: "idle" },
    turns,
  };
}

function mergeThreads(result, params, sidebar, listing) {
  const hidden = new Set(Array.isArray(sidebar?.hidden_thread_ids) ? sidebar.hidden_thread_ids : []);
  const data = result.data.filter(row => !hidden.has(row.id ?? row.threadId ?? row) ||
    row.status?.activeFlags?.some(flag => ["waitingOnApproval", "waitingOnUserInput"].includes(flag)));
  if (Array.isArray(listing?.threads) && !params.cursor && !params.archived && !params.sectionId && !params.parentThreadId &&
      !params.ancestorThreadId && !params.attachedToThreadId) {
    const seen = new Set(data.map(row => row.id));
    const dirs = [params.cwd].flat().filter(Boolean);
    for (const row of listing.threads.map(thread)) {
      if (seen.has(row.id) || hidden.has(row.id) || params.excludedThreadIds?.includes(row.id) ||
          (dirs.length && !dirs.includes(row.cwd)) ||
          (params.modelProviders?.length && !params.modelProviders.includes(row.modelProvider)) ||
          (params.sourceKinds?.length && !params.sourceKinds.includes(row.source)) ||
          (params.searchTerm && !row.name.toLowerCase().includes(params.searchTerm.toLowerCase()))) continue;
      data.push(row);
    }
    if (data.length && listing.threads.length) {
      const key = params.sortKey === "created_at" ? "createdAt" : "updatedAt";
      data.sort((a, b) => (params.sortDirection === "asc" ? 1 : -1) * (a[key] - b[key]));
    }
  }
  return { ...result, data };
}

function containsModel(value) {
  return external(value) || (value && typeof value === "object" && Object.values(value).some(containsModel));
}

async function draft(params, native) {
  const edits = Array.isArray(params.edits) ? params.edits : [];
  const model = edits.find(e => /^(profiles\.[\w-]+\.)?model$/.test(e.keyPath) && external(e.value));
  const effort = model && edits.find(e => e.keyPath === model.keyPath + "_reasoning_effort");
  if (Object.keys(params).some(key => !["edits", "filePath", "expectedVersion", "reloadUserConfig"].includes(key)) ||
      !model || edits.length !== (effort ? 2 : 1) || params.filePath != null || params.expectedVersion != null ||
      edits.some(e => !Object.hasOwn(e, "value") || (e.mergeStrategy != null && e.mergeStrategy !== "upsert") ||
        Object.keys(e).some(key => !["keyPath", "value", "mergeStrategy"].includes(key))))
    throw new BridgeError("仅支持外部模型草稿选项，未写入原生配置");
  const selected = models(await api("models")).find(m => m.id === model.value);
  if (!selected || (effort?.value != null && !selected.supportedReasoningEfforts.some(e => e.reasoningEffort === effort.value)))
    throw new BridgeError("外部模型或推理强度不可用");
  const { result } = await native("config/read", { includeLayers: true });
  const layer = result?.layers?.find(l => l.name?.type === "user" && typeof l.name.file === "string" &&
    path.isAbsolute(l.name.file) && typeof l.version === "string");
  if (!layer) throw new BridgeError("无法读取原生配置版本");
  const { name, version } = layer;
  return { status: "okOverridden", filePath: name.file, version, overriddenMetadata: {
    message: "Neko 选模仅在当前窗口生效，原生配置未修改。", overridingLayer: { name, version },
    effectiveValue: { model: result.config?.model ?? null, model_reasoning_effort: result.config?.model_reasoning_effort ?? null },
  } };
}

const active = new Map();
async function startTurn(message, params, model) {
  const { threadId, input } = params;
  if (!Array.isArray(input) || !input.length || input.some(i => i.type !== "text" || typeof i.text !== "string"))
    throw new BridgeError("外部引擎仅支持文本输入");
  const text = input.map(i => i.text).join("\n");
  if (active.has(threadId)) throw new BridgeError("该会话正在执行");
  const controller = new AbortController();
  const current = { controller, turnId: null };
  active.set(threadId, current);
  const timeout = setTimeout(() => controller.abort(), 10000);
  let turn, item;
  try {
    const response = await request("turns", { thread_id: threadId, text, model,
      effort: params.effort ?? params.collaborationMode?.settings?.reasoning_effort }, controller.signal);
    const lines = createInterface({ input: Readable.fromWeb(response.body) });
    for await (const line of lines) {
      const frame = JSON.parse(line);
      if (!turn) {
        if (!frame.turn_id) throw new BridgeError("无效的 Neko 轮次回执");
        clearTimeout(timeout);
        const id = frame.turn_id;
        current.turnId = id;
        turn = { id, items: [], status: "inProgress", error: null };
        reply(message, { result: { turn } });
        notify("turn/started", { threadId, turn });
        const user = userItem(id, text);
        turn.items.push(user);
        notify("item/started", { threadId, turnId: id, item: user });
        notify("item/completed", { threadId, turnId: id, item: user });
        item = agentItem(id, "");
        notify("item/started", { threadId, turnId: id, item });
      } else if (typeof frame.delta === "string") {
        item.text += frame.delta;
        notify("item/agentMessage/delta", { threadId, turnId: turn.id, itemId: item.id, delta: frame.delta });
      } else if (frame.status === "completed" || frame.status === "failed") {
        item.text = frame.answer ?? item.text;
        turn.status = frame.status;
        if (turn.status === "failed") turn.error = failed();
        break;
      }
    }
    if (!turn || turn.status === "inProgress") throw new BridgeError("Neko 轮次连接中断");
  } catch (error) {
    if (!turn) throw error;
    turn.status = controller.signal.aborted ? "interrupted" : "failed";
    if (turn.status === "failed") turn.error = failed();
  } finally {
    clearTimeout(timeout);
    active.delete(threadId);
    if (turn) {
      turn.items.push(item);
      notify("item/completed", { threadId, turnId: turn.id, item });
      notify("turn/completed", { threadId, turn });
    }
  }
}

function qualifyCopilotResult(payload, copilotThreads) {
  if (!payload || typeof payload !== "object") return payload;
  const remember = row => {
    if (!row || typeof row !== "object") return row;
    if (row.thread && typeof row.thread === "object") return { ...row, thread: remember(row.thread) };
    if (row.modelProvider !== "codex-copilot") return row;
    const prev = copilotThreads.get(row.id);
    const raw = (row === payload.thread ? payload.model ?? row.model : prev?.model ?? row.model) ?? "";
    const slug = raw.startsWith(copilotPrefix) ? raw.slice(copilotPrefix.length) : raw;
    const rawEffort = row === payload.thread && Object.hasOwn(payload, "reasoningEffort")
      ? payload.reasoningEffort : row.reasoningEffort;
    const effort = typeof rawEffort === "string" || (row === payload.thread && rawEffort === null)
      ? rawEffort : prev?.effort;
    if (row.id) copilotThreads.set(row.id, { ...prev, model: slug || prev?.model, effort });
    return { ...row, ...(slug ? { model: copilotPrefix + slug } : {}) };
  };
  const out = { ...payload };
  if (out.thread) out.thread = remember(out.thread);
  if (Array.isArray(out.data)) out.data = out.data.map(remember);
  const isProvider = out.modelProvider === "codex-copilot" || out.thread?.modelProvider === "codex-copilot" ||
    out.threadSettings?.modelProvider === "codex-copilot" || copilotThreads.has(out.threadId ?? "");
  const qualify = m => typeof m === "string" && !m.startsWith(copilotPrefix) ? copilotPrefix + m : m;
  if (isProvider) {
    if (typeof out.model === "string") out.model = qualify(out.model);
    if (out.collaborationMode?.settings?.model) {
      out.collaborationMode = { ...out.collaborationMode,
        settings: { ...out.collaborationMode.settings, model: qualify(out.collaborationMode.settings.model) } };
    }
    if (out.threadSettings) {
      out.threadSettings = { ...out.threadSettings,
        ...(out.threadSettings.model ? { model: qualify(out.threadSettings.model) } : {}),
        ...(out.threadSettings.collaborationMode?.settings?.model ? {
          collaborationMode: { ...out.threadSettings.collaborationMode,
            settings: { ...out.threadSettings.collaborationMode.settings,
              model: qualify(out.threadSettings.collaborationMode.settings.model) } } } : {}) };
    }
  }
  return out;
}

function proxy(child, online, copilotProvider) {
  const pending = new Map();
  const titleThreads = new Set();
  const copilotThreads = new Map();
  const copilotLoaded = new Set();
  const write = line => child.stdin.write(line + "\n");
  function native(method, params) {
    const id = "neko:" + randomUUID();
    return new Promise((resolve, reject) => {
      pending.set(id, { resolve, reject });
      write(JSON.stringify({ id, method, params }));
    });
  }
  createInterface({ input: child.stdout }).on("line", line => {
    let message;
    try { message = JSON.parse(line); } catch {}
    if (message?.method == null && pending.has(message?.id)) {
      pending.get(message.id).resolve(message);
      pending.delete(message.id);
    } else if (message?.method && message.params && copilotProvider) {
      send({ ...message, params: qualifyCopilotResult(message.params, copilotThreads) });
    } else process.stdout.write(line + "\n");
  });
  child.on("close", () => {
    for (const { reject } of pending.values()) reject(new BridgeError("Codex 已退出"));
    for (const { controller } of active.values()) controller.abort();
    process.stdin.destroy();
  });

  async function route(msg, line) {
    const { method } = msg;
    if (!method || msg.id == null) return write(line);
    const p = msg.params ?? {};
    const nested = p.collaborationMode?.settings;
    const model = [p.model, nested?.model].find(external) ?? p.model ?? nested?.model;
    if (method.startsWith("config/") && /write$/i.test(method) && containsModel(p)) {
      if (!online) throw new BridgeError("Neko 未连接，未写入原生配置");
      if (method !== "config/batchWrite") throw new BridgeError("不能持久化外部模型");
      return reply(msg, { result: await draft(p, native) });
    }
    if (method === "model/list" || method === "thread/list") {
      // Keep native IDs, metadata, timing and ordering intact when the
      // startup probe failed. Never pass a reserved config write through.
      if (!online) return write(line);
      const nativeParams = method === "thread/list" && p.modelProviders == null && copilotProvider
        ? { ...p, modelProviders: [] } : p;
      const [response, catalog, sidebar, listing] = await Promise.all([
        native(method, nativeParams),
        method === "model/list" && !p.cursor ? api("models").catch(() => null) : null,
        method === "thread/list" ? api("sidebar?sync=true").catch(() => null) : null,
        method === "thread/list" && !p.cursor ? api("threads").catch(() => null) : null,
      ]);
      if (response.error) return reply(msg, { error: response.error });
      let result = copilotProvider ? qualifyCopilotResult(response.result, copilotThreads) : response.result;
      if (Array.isArray(result?.data)) {
        if (Array.isArray(catalog?.models)) {
          const seen = new Set(result.data.flatMap(row => [row.model, row.id]));
          result.data.push(...models(catalog).filter(m => !seen.has(m.id)));
        }
        if (method === "thread/list") result = mergeThreads(result, p, sidebar, listing);
      }
      return reply(msg, { result });
    }
    if ((method === "thread/start" && p.ephemeral === true) ||
        (external(model) && (p.ephemeral === true || titleThreads.has(p.threadId)))) {
      if (external(p.model)) delete p.model;
      if (external(nested?.model)) delete nested.model;
      if (p.modelProvider?.startsWith("neko:")) delete p.modelProvider;
      const { result, error } = await native(method, p);
      if (method === "thread/start" && result?.thread?.id) titleThreads.add(result.thread.id);
      return reply(msg, error ? { error } : { result });
    }
    if (copilotProvider && p.threadId && !owned(p.threadId) && !copilotThreads.has(p.threadId) &&
        (method.startsWith("thread/") || method.startsWith("turn/")) && (!external(model) || isCopilot(model))) {
      const probe = await native("thread/read", { threadId: p.threadId, includeTurns: false });
      if (!probe.error && probe.result) qualifyCopilotResult(probe.result, copilotThreads);
    }
    if (copilotProvider && !owned(p.threadId) && (isCopilot(model) || copilotThreads.has(p.threadId))) {
      if (external(model) && !isCopilot(model)) throw new BridgeError("切换其他引擎请新建会话");
      if (method !== "thread/start" && !copilotThreads.has(p.threadId))
        throw new BridgeError("已有原生会话不能切换模型来源，请新建会话");
      const query = structuredClone(p);
      const saved = copilotThreads.get(p.threadId);
      if (["thread/start", "thread/resume", "thread/fork", "thread/settings/update", "turn/start", "turn/addUserMessage"].includes(method)) {
        const slug = isCopilot(model) ? model.slice(copilotPrefix.length) : (!external(model) && model ? model : saved?.model);
        if (!slug) throw new BridgeError("请选择有效的 Copilot 模型");
        query.model = slug;
        if (query.collaborationMode?.settings) query.collaborationMode.settings.model = slug;
      }
      if (["thread/start", "thread/resume", "thread/fork"].includes(method)) {
        query.modelProvider = "codex-copilot";
        query.config = { ...query.config, ...(copilotProvider.model_catalog_json ? { model_catalog_json: copilotProvider.model_catalog_json } : {}) };
        if (method === "thread/resume" && saved?.effort != null && !Object.hasOwn(query.config, "model_reasoning_effort"))
          query.config.model_reasoning_effort = saved.effort;
      }
      if (method === "turn/start" && p.threadId && !copilotLoaded.has(p.threadId)) {
        const resumed = await native("thread/resume", {
          threadId: p.threadId, model: saved?.model, modelProvider: "codex-copilot",
          config: { ...(copilotProvider.model_catalog_json ? { model_catalog_json: copilotProvider.model_catalog_json } : {}),
            ...(saved?.effort != null ? { model_reasoning_effort: saved.effort } : {}) },
        });
        if (!resumed.error && resumed.result) { qualifyCopilotResult(resumed.result, copilotThreads); copilotLoaded.add(p.threadId); }
      }
      const { result, error } = await native(method, query);
      if (!error && ["thread/start", "thread/resume", "thread/fork"].includes(method) && result?.thread?.id)
        copilotLoaded.add(result.thread.id);
      return reply(msg, error ? { error } : { result: qualifyCopilotResult(result, copilotThreads) });
    }
    if (!owned(p.threadId) && !external(model)) return write(line);
    if (!online) throw new BridgeError("Neko 未连接，外部会话不可用");
    if (method === "thread/start" || (owned(p.threadId) && ["thread/read", "thread/resume"].includes(method))) {
      const row = method === "thread/start" ? await api("threads", { model, cwd: p.cwd })
        : await api("threads/" + p.threadId);
      const info = thread(row);
      if (model && model !== info.model) throw new BridgeError("请为不同模型新建会话");
      if (method === "thread/read") {
        if (p.includeTurns === false) info.turns = [];
        return reply(msg, { result: { thread: info } });
      }
      reply(msg, { result: { thread: info, model: info.model, modelProvider: info.modelProvider,
        cwd: info.cwd, approvalPolicy: "on-request", approvalsReviewer: "user",
        sandbox: { type: "readOnly" }, reasoningEffort: null } });
      if (method === "thread/start") notify("thread/started", { thread: info });
      return;
    }
    if (owned(p.threadId) && method === "turn/start") return startTurn(msg, p, model);
    if (owned(p.threadId) && method === "turn/interrupt" && active.get(p.threadId)?.turnId === p.turnId && p.turnId) {
      active.get(p.threadId).controller.abort();
      return reply(msg, { result: {} });
    }
    throw new BridgeError("该会话不支持此操作，切换引擎请新建会话");
  }

  const tasks = new Set();
  createInterface({ input: process.stdin }).on("line", line => {
    let message;
    try { message = JSON.parse(line); } catch { return write(line); }
    const task = route(message, line).catch(error => reply(message, {
      error: { code: -32000, message: error instanceof BridgeError ? error.message : "Neko 不可用，请检查连接和授权" },
    })).finally(() => tasks.delete(task));
    tasks.add(task);
  }).on("close", async () => {
    await Promise.allSettled(tasks);
    child.stdin.end();
  });
}

async function main() {
  const exe = binary();
  const passthrough = ["--version", "-V", "--print-startup-config", "--startup-sign-out", "--startup-oauth"];
  const server = args[0] === "app-server" && !args.some(arg => passthrough.includes(arg));
  let extra = [];
  let online = false;
  let copilotProvider = null;
  if (server) {
    try {
      const catalog = await api("models");
      online = Array.isArray(catalog.models);
      if (catalog.provider?.name === "codex-copilot") {
        extra = providerArgs(catalog.provider);
        if (extra.length) copilotProvider = catalog.provider;
      }
    } catch { /* Native discovery remains available without Neko. */ }
  }
  const childEnv = { ...env };
  for (const key of ["NEKO_AGENT_TOKEN", "PERSONAL_AGENT_TOKEN", "AGENT_TOKEN"]) delete childEnv[key];
  const child = spawn(exe, [...args, ...extra], {
    env: childEnv, stdio: server ? ["pipe", "pipe", "inherit"] : "inherit",
  });
  for (const signal of ["SIGINT", "SIGTERM", "SIGHUP"]) process.on(signal, () => child.kill(signal));
  child.on("error", () => { process.exitCode = 1; console.error("原生 Codex 启动失败"); });
  child.on("close", code => { process.exitCode = code ?? 1; });
  if (server) {
    child.stdin.on("error", () => child.kill());
    proxy(child, online, copilotProvider);
  }
}

main().catch(error => {
  console.error(error instanceof BridgeError ? error.message : "Codex 桥启动失败");
  process.exitCode = 1;
});
