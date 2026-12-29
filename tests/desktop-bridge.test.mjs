import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtempSync, mkdirSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import path from "node:path";
import { createInterface } from "node:readline";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { resolveLocalNekoEndpoint } from "../plugins/neko-plugin-dev-projects/local_endpoint.mjs";

const bridge = fileURLToPath(new URL("../plugins/neko-plugin-dev-projects/desktop_app_server.mjs", import.meta.url));
const native = fileURLToPath(new URL("native-codex.mjs", import.meta.url));
const model = "neko/claude/sonnet";
const copilotModel = "neko/codex-copilot/gpt-1.0-fixture";
const id = "neko-01234567-1234-1234-1234-0123456789ab";
const row = { id, model, cwd: "/tmp", created_at: 2, updated_at: 3, preview: "外部会话" };
const token = "test-only";
const selection = {
  filePath: null, expectedVersion: null, reloadUserConfig: true,
  edits: [{ keyPath: "model", value: model, mergeStrategy: "upsert" },
    { keyPath: "model_reasoning_effort", value: "high", mergeStrategy: "upsert" }],
};

async function rpc(t, url) {
  const child = spawn(bridge, ["app-server"], { env: {
    PATH: process.env.PATH, NEKO_AGENT_URL: url, NEKO_AGENT_TOKEN: token, NEKO_REAL_CODEX_BIN: native,
  }, stdio: ["pipe", "pipe", "inherit"] });
  const lines = createInterface({ input: child.stdout })[Symbol.asyncIterator]();
  const next = async () => JSON.parse((await lines.next()).value);
  t.after(() => { child.stdin.end(); if (child.exitCode === null) child.kill(); });
  let serial = 0;
  const call = async (method, params = {}) => {
    child.stdin.write(JSON.stringify({ id: ++serial, jsonrpc: "2.0", method, params }) + "\n");
    const response = await next();
    assert.equal(response.id, serial);
    return response;
  };
  const batch = async requests => {
    const payload = requests.map(([method, params = {}]) => ({ id: ++serial, jsonrpc: "2.0", method, params }));
    child.stdin.write(payload.map(value => JSON.stringify(value) + "\n").join(""));
    const responses = new Map();
    for (const _ of payload) {
      const response = await next();
      responses.set(response.id, response.result);
    }
    return payload.map(({ id }) => responses.get(id));
  };
  return { call, next, batch };
}

async function host(t, mode = "", onRead) {
  const server = createServer(async (req, res) => {
    assert.equal(req.headers.authorization, "Bearer " + token);
    assert.ok(req.url.startsWith("/api/plugins/neko-plugin-dev-projects/api/projects/desktop-"));
    if (mode === "stall") return;
    if (mode === "deny") { res.writeHead(401); return res.end("private-body"); }
    const endpoint = req.url.split("desktop-")[1];
    if (onRead && req.method === "GET") await onRead(endpoint);
    let body = "";
    for await (const chunk of req) body += chunk;
    if (endpoint === "turns") {
      assert.equal(JSON.parse(body).thread_id, id);
      res.write('{"turn_id":"t1"}\n{"delta":"答"}\n');
      if (mode === "interrupt") return;
      if (mode === "truncate") return res.end();
      return res.end('{"delta":"复"}\n{"status":"completed","answer":"答复"}\n');
    }
    const data = {
      models: { models: [
          { id: model, efforts: ["high"] },
          { id: copilotModel, efforts: ["medium", "high"], display_name: "Copilot · GPT-1.0 Fixture", input_modalities: ["text", "image"], default_effort: "high" },
        ],
        provider: { name: "codex-copilot", base_url: "http://127.0.0.1:22690", model_catalog_json: "/test/copilot-models.json" } },
      threads: body ? row : { threads: [row] },
      ["threads/" + id]: { ...row, turns: [{ id: "t1", prompt: "问", answer: "答复", status: "completed" }] },
      "sidebar?sync=true": { hidden_thread_ids: ["member"], hidden_ids: ["main"] },
    };
    res.end(JSON.stringify(data[endpoint]));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => { server.close(); server.closeAllConnections(); });
  return "http://127.0.0.1:" + server.address().port;
}

test("overlapping refreshes share list reads only until completion and retain per-call filters", { timeout: 8000 }, async t => {
  const counts = {};
  const url = await host(t, "", async endpoint => {
    counts[endpoint] = (counts[endpoint] ?? 0) + 1;
    await new Promise(resolve => setTimeout(resolve, 40));
  });
  const { batch, call } = await rpc(t, url);
  const [first, filtered, ...rest] = await batch([
    ["thread/list"], ["thread/list", { excludedThreadIds: [id] }],
    ...Array(10).fill(["thread/list"]), ["model/list"], ["model/list"],
  ]);
  assert.ok(first.data.some(t => t.id === id));
  assert.ok(filtered.data.every(t => t.id !== id));
  assert.ok(rest.every(r => r.data.length));
  assert.deepEqual(counts, { models: 2, "sidebar?sync=true": 1, threads: 1 }); // includes startup probe
  await call("thread/list", { archived: true });
  assert.equal(counts.threads, 1);
  await call("thread/list");
  assert.deepEqual(counts, { models: 2, "sidebar?sync=true": 3, threads: 2 });
});

test("non-server commands pass arguments unchanged", () => {
  for (const args of [["--version"], ["exec", "app-server"], ["--startup-oauth"], ["app-server", "--version"], ["app-server", "--startup-oauth"]]) {
    const output = execFileSync(bridge, args, { env: { PATH: process.env.PATH, NEKO_REAL_CODEX_BIN: native } });
    assert.deepEqual(JSON.parse(output), args);
  }
});

test("stdio bridges require an explicit origin or a valid host record and never read .env", t => {
  const home = mkdtempSync(path.join(tmpdir(), "neko-bridge-"));
  t.after(() => rmSync(home, { recursive: true, force: true }));
  const env = { PERSONAL_AGENT_HOME: home };
  const dir = path.join(home, "runtime");
  const record = path.join(dir, "server.json");
  mkdirSync(dir);
  assert.equal(resolveLocalNekoEndpoint(env), null);
  const source = path.join(home, "source.json");
  writeFileSync(source, JSON.stringify({ host: "::", port: 19877, project_root: home }));
  writeFileSync(path.join(home, ".env"), "AGENT_TOKEN=must-not-read\n");
  symlinkSync(source, record);
  assert.equal(resolveLocalNekoEndpoint(env), null);
  rmSync(record);
  writeFileSync(record, JSON.stringify({ host: "::", port: 19877, project_root: home }));
  const found = resolveLocalNekoEndpoint(env);
  assert.equal(found.base.origin, "http://[::1]:19877");
  assert.equal(found.token, "");
  assert.equal(resolveLocalNekoEndpoint({ ...env, NEKO_AGENT_TOKEN: "test-only" }).token, "test-only");
  for (const url of ["https://example.test", "http://localhost:0", "http://localhost/nested",
    "http://user:password@localhost", "http://localhost/?x=1"]) {
    assert.equal(resolveLocalNekoEndpoint({ ...env, NEKO_AGENT_URL: url }), null);
  }
  writeFileSync(record, JSON.stringify({ host: "example.test", port: 19877 }));
  assert.equal(resolveLocalNekoEndpoint(env), null);
  writeFileSync(record, " ".repeat(16385));
  assert.equal(resolveLocalNekoEndpoint(env), null);
});

test("native provider args, model picker, draft override, titles and sidebar", { timeout: 8000 }, async t => {
  const { call } = await rpc(t, await host(t));
  const init = (await call("initialize")).result;
  assert.equal(init.token, undefined);
  assert.ok(init.args.includes('model_providers.codex-copilot.wire_api="responses"'));
  assert.ok(!init.args.some(arg => arg.startsWith("model_provider=")));
  const models = (await call("model/list")).result.data;
  assert.deepEqual(models.map(m => m.model), ["native", model, copilotModel]);
  assert.equal(models[1].hidden, false);
  assert.equal(models[1].isDefault, false);
  assert.equal(models[1].supportedReasoningEfforts[0].reasoningEffort, "high");
  assert.equal(models[2].displayName, "Copilot · GPT-1.0 Fixture");
  assert.deepEqual(models[2].inputModalities, ["text", "image"]);
  assert.equal(models[2].defaultReasoningEffort, "high");
  const draft = (await call("config/batchWrite", selection)).result;
  assert.equal(draft.status, "okOverridden");
  assert.equal(draft.version, "rev-7");
  assert.equal(draft.filePath, "/test/config.toml");
  assert.equal(draft.overriddenMetadata.effectiveValue.model, "native");
  const profile = selection.edits.map(e => ({ ...e, keyPath: "profiles.work." + e.keyPath }));
  assert.equal((await call("config/batchWrite", { ...selection, edits: profile })).result.status, "okOverridden");
  assert.ok((await call("config/batchWrite", { edits: [{ keyPath: "model", value: "neko/unknown/foo" }] })).error);
  assert.ok((await call("config/batchWrite", { edits: [profile[0], { ...profile[1], value: "bad" }] })).error);
  assert.ok((await call("config/batchWrite", { edits: [...selection.edits, { keyPath: "other", value: true }] })).error);
  assert.ok((await call("config/value/write", { keyPath: "model", value: model })).error);
  const title = (await call("thread/start", { ephemeral: true, model, collaborationMode: { settings: { model } } })).result;
  assert.deepEqual(title.params, { ephemeral: true, collaborationMode: { settings: {} } });
  assert.equal((await call("turn/start", { threadId: title.thread.id, model })).result.params.model, undefined);
  const page = (await call("thread/list")).result;
  assert.deepEqual(page.data.map(r => r.id), [id, "main", "waiting", "failed"]);
  assert.equal(page.nextCursor, "next");
  assert.deepEqual((await call("thread/list", { cursor: "next" })).result.data.map(r => r.id), ["main", "waiting", "failed"]);
  assert.equal((await call("thread/read", { threadId: "member" })).result.params.threadId, "member");
  const copilotStarted = (await call("thread/start", { model: copilotModel, cwd: "/tmp", collaborationMode: { settings: { model: copilotModel } } })).result;
  assert.equal(copilotStarted.thread.id, "copilot-thread");
  assert.equal(copilotStarted.model, copilotModel);
  assert.equal(copilotStarted.params.model, "gpt-1.0-fixture");
  assert.equal(copilotStarted.params.modelProvider, "codex-copilot");
  assert.equal(copilotStarted.params.config.model_catalog_json, "/test/copilot-models.json");
  const copilotTurn = (await call("turn/start", { threadId: "copilot-thread", input: [{ type: "image", url: "file:///a.png" }] })).result;
  assert.equal(copilotTurn.params.model, "gpt-1.0-fixture");
});

for (const mode of ["normal", "truncate"]) {
  test("external turn, history and completion: " + mode, { timeout: 8000 }, async t => {
    const { call, next } = await rpc(t, await host(t, mode));
    assert.equal((await call("thread/start", { model })).result.thread.id, id);
    assert.equal((await next()).method, "thread/started");
    assert.ok((await call("turn/start", { threadId: id, input: [{ type: "image" }] })).error);
    const start = await call("turn/start", { threadId: id, input: [{ type: "text", text: "问" }] });
    assert.equal(start.result.turn.id, "t1");
    assert.equal((await next()).method, "turn/started");
    let text = "";
    for (;;) {
      const { method, params } = await next();
      if (method === "item/agentMessage/delta") text += params.delta;
      if (method === "turn/completed") {
        assert.equal(params.turn.status, mode === "normal" ? "completed" : "failed");
        break;
      }
    }
    assert.equal(text, mode === "normal" ? "答复" : "答");
    for (const method of ["thread/read", "thread/resume"]) {
      const { thread } = (await call(method, { threadId: id })).result;
      assert.equal(thread.turns[0].items[1].text, "答复");
    }
  });
}

for (const mode of ["offline", "deny", "stall"]) {
  test("native fallback: " + mode, { timeout: 12000 }, async t => {
    const { call } = await rpc(t, mode === "offline" ? "http://127.0.0.1:1" : await host(t, mode));
    assert.equal((await call("model/list")).result.data.length, 1);
    assert.equal((await call("thread/list")).result.data.length, 4);
    const input = [{ type: "text", text: "原生消息" }];
    assert.deepEqual((await call("turn/start", { threadId: "main", input })).result.params.input, input);
    const edits = [{ keyPath: "model", value: "native" }];
    assert.deepEqual((await call("config/batchWrite", { edits })).result.params.edits, edits);
    const error = (await call("config/batchWrite", selection)).error;
    assert.ok(error && !error.message.includes("private-body"));
    assert.ok((await call("thread/start", { model })).error);
  });
}

test("interrupt keeps stdio responsive and finishes the active turn", { timeout: 8000 }, async t => {
  const { call, next } = await rpc(t, await host(t, "interrupt"));
  const body = { threadId: id, input: [{ type: "text", text: "问题" }] };
  const { result } = await call("turn/start", body);
  while ((await next()).method !== "item/agentMessage/delta") { /* drain item events */ }
  assert.ok((await call("turn/start", body)).error);
  assert.deepEqual((await call("turn/interrupt", { threadId: id, turnId: result.turn.id })).result, {});
  assert.equal((await next()).method, "item/completed");
  const completed = await next();
  assert.equal(completed.method, "turn/completed");
  assert.equal(completed.params.turn.status, "interrupted");
  assert.equal((await call("initialize")).result.method, "initialize");
});
