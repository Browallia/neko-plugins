import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { createRequire, isBuiltin, registerHooks } from "node:module";
import path from "node:path";
import test, { type TestContext } from "node:test";
import { pathToFileURL } from "node:url";
import {
  codexSessionId, createProjectsClient, parseProjectHash, projectHash, PROJECT_PLUGIN_ID, type Project, type ProjectApi, type ProjectMessage,
} from "../plugins/neko-plugin-dev-projects/ui_src/projects-client.ts";
import type { ComposeRequest, HostBridge, ScopedEvent } from "../plugins/neko-plugin-dev-projects/ui_src/workbench-bridge.d.ts";

if (!process.env.PA_HOST) throw new Error("Set PA_HOST to the Neko host checkout");
const hostFrontend = path.resolve(process.env.PA_HOST, "frontend");
const hostSource = (file: string) => pathToFileURL(path.join(hostFrontend, "src", file)).href;
const hostRequire = createRequire(path.join(hostFrontend, "package.json"));
const ts = createRequire(import.meta.url)("typescript");
const loader = registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith(".") && context.parentURL) {
      for (const suffix of [".tsx", ".ts"]) {
        if (existsSync(new URL(specifier + suffix, context.parentURL))) return nextResolve(specifier + suffix, context);
      }
      return nextResolve(specifier, context);
    }
    if (!isBuiltin(specifier) && !specifier.startsWith("file:") && !specifier.startsWith("data:")) {
      try {
        return { url: pathToFileURL(hostRequire.resolve(specifier)).href, shortCircuit: true };
      } catch {}
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".css")) return { format: "module", source: "", shortCircuit: true };
    if (!url.endsWith(".tsx")) return nextLoad(url, context);
    return {
      format: "module", shortCircuit: true,
      source: ts.transpileModule(readFileSync(new URL(url), "utf8"), {
        compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext, jsx: ts.JsxEmit.ReactJSX },
      }).outputText,
    };
  },
});
const { Window } = await import("happy-dom");
const window = new Window({ url: "http://localhost" });
Object.assign(globalThis, {
  window, document: window.document, localStorage: window.localStorage, IS_REACT_ACT_ENVIRONMENT: true,
});
const { createRoot } = await import("react-dom/client");
const React = await import("react");
const { act, createElement, useRef, useState } = React;
const jsxRuntime = await import("react/jsx-runtime");
const { initialView, useAppHistory } = await import(hostSource("hooks/use-plugin-history.ts"));
const { createScopedPluginApi, createPluginStorage } = await import(hostSource("plugin-views/host-bridge.ts"));
const { CatThinking } = await import(hostSource("components/cat-thinking.tsx"));
const { ChatInput, SendButton } = await import(hostSource("components/chat-entry.tsx"));
const { QuoteBlock, QuoteButton } = await import(hostSource("components/chat-blocks.tsx"));
const { Markdown } = await import(hostSource("components/markdown.tsx"));
const { DialogClose, ModalDialog, SheetHandle } = await import(hostSource("components/modal-dialog.tsx"));
const { createWorkbench } = await import("../plugins/neko-plugin-dev-projects/ui/workbench.js");
const ProjectsPanel = createWorkbench({ React, jsxRuntime, ui: { CatThinking, ChatInput, SendButton, QuoteBlock, QuoteButton, Markdown, ModalDialog, DialogClose, SheetHandle } });
loader.deregister();

const routes = [{ route_hash: "#projects" }];
const base = "plugins/neko-plugin-dev-projects/api/projects";
const detail = base + "/alpha";
const messages = detail + "/messages";
const now = "2026-10-26T10:45:00Z";
const uuid = /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/;
function project(overrides: Partial<Project> = {}): Project {
  return {
    id: "alpha", title: "注册流程", goal: "优化注册体验", revision: 3, status: "idle", updated_at: now,
    summary: "", next_step: "", blocker: "", document: "", criteria: [], tracks: [], tasks: [], ...overrides,
  };
}

type Bridge = Partial<Pick<HostBridge, "chat" | "storage" | "renderSubtasks">>;
async function mount(t: TestContext, fetch: ProjectApi, hash = "#projects/alpha", bridge?: Bridge,
  ownerApi: ProjectApi = async () => Response.json({ revision: 0, override: null, items: [],
    global_default: { provider: "codex", model: "default" }, global_availability: "available" })) {
  window.history.replaceState(null, "", "/" + hash);
  const host = window.document.createElement("div");
  window.document.body.append(host);
  const root = createRoot(host);
  const listeners = new Set<(event: ScopedEvent) => void>();
  const subscribeEvents = (listener: (event: ScopedEvent) => void) => {
    listeners.add(listener);
    return () => listeners.delete(listener);
  };
  const api = createScopedPluginApi(PROJECT_PLUGIN_ID, (path, init) =>
    path.endsWith("/owner-route") ? ownerApi(path, init) : fetch(path, init));
  t.after(() => {
    act(() => root.unmount());
    host.remove();
    window.localStorage.clear();
    assert.equal(listeners.size, 0);
  });
  function RoutedProjects() {
    const [view, setView] = useState<string>(() => initialView(window.location.hash, routes));
    const navigation = useAppHistory(view, useRef(null), setView, routes);
    return createElement(ProjectsPanel, {
      api, subscribeEvents, bridge, routeHash: view, hash: navigation.workspaceHash, writeHash: navigation.writeWorkspaceHash,
    });
  }
  await act(async () => { root.render(createElement(RoutedProjects)); });
  function button(label: string) {
    const buttons = [...host.querySelectorAll("button")];
    const match = buttons.find(b => b.getAttribute("aria-label") === label || b.textContent.trim() === label)
      ?? buttons.find(b => b.textContent.includes(label));
    assert.ok(match, `找不到「${label}」：${host.textContent}`);
    return match;
  }
  return {
    host, button,
    click: (label: string) => act(async () => { button(label).click(); }),
    publish: (event: ScopedEvent = { type: "sync" }) => act(async () => {
      for (const fn of listeners) fn(event);
    }),
    type: (text: string, selector = ".pr-compose textarea") => act(async () => {
      const input = host.querySelector(selector);
      assert.ok(input, selector);
      const descriptor = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(input), "value")!;
      descriptor.set!.call(input, text);
      input.dispatchEvent(new window.Event("input", { bubbles: true }));
    }),
  };
}

test("project links stay in the workspace; invalid IDs and revisions cannot start writes", () => {
  assert.equal(parseProjectHash(projectHash("proj-123", "#work"), "#work"), "proj-123");
  const client = createProjectsClient(async () => assert.fail("unexpected request"));
  for (const id of ["", "..", "a/b", "a\\b", "a?b", "#a", "%2f", "a\0b"]) {
    assert.throws(() => client.send(id, "请继续", "x"));
    assert.equal(parseProjectHash("#projects/" + encodeURIComponent(id)), undefined);
  }
  assert.equal(parseProjectHash("#projects/%zz"), undefined);
  assert.equal(parseProjectHash("#other/alpha"), undefined);
  assert.throws(() => client.update("alpha", 0, { action: "pause" }));
  assert.throws(() => client.update("alpha", 1.5, { action: "pause" }));
});

test("new project has one goal field, retries with the same UUID, and opens its real project route", async t => {
  const calls: string[] = [];
  const writes: { request_id: string; goal: string }[] = [];
  const ui = await mount(t, async (path, init) => {
    calls.push(`${init?.method} ${path}`);
    if (init?.method === "POST") {
      writes.push(JSON.parse(String(init.body)));
      if (writes.length === 1) return Response.json({ detail: "请重试" }, { status: 503 });
      return Response.json(project(), { status: 201 });
    }
    return Response.json(path === detail ? project() : { items: [] });
  }, "#projects");
  await ui.click("新建项目");
  assert.equal(ui.host.querySelectorAll("dialog input, dialog textarea[name=goal], dialog select").length, 1);
  assert.equal(ui.button("创建项目").disabled, true);
  await ui.type("  优化注册体验  ", 'dialog textarea[name="goal"]');
  await ui.click("创建项目");
  assert.match(ui.host.textContent, /请重试/);
  await ui.click("创建项目");
  assert.match(writes[0].request_id, uuid);
  assert.deepEqual(writes[0], { goal: "优化注册体验", request_id: writes[0].request_id });
  assert.deepEqual(writes[1], writes[0]);
  assert.equal(window.location.hash, "#projects/alpha");
  assert.deepEqual(calls, [`GET ${base}`, `POST ${base}`, `POST ${base}`, `GET ${detail}`, `GET ${messages}`]);
  assert.equal(ui.host.querySelectorAll(".pr-message").length, 0);
});

test("list surfaces blockers and stale data; work shows only recorded evidence and explicit verification", async t => {
  const item = project({
    status: "waiting", blocker: "需要测试账号", next_step: "补齐测试", summary: "已核对需求", stale: true,
    tracks: [{ title: "注册表单", note: "输入校验", refs: ["https://example.org/issues/23"], task_ids: [12] }],
    criteria: [{ text: "样式检查", verified: false, evidence: "待复核" },
      { text: "表单检查", verified: true, evidence: "#12 检查通过" }],
    document: "## 流程说明\n\n[记录](docs/check.md)",
  });
  const items = [project({ id: "b", title: "普通项目" }), item, project({ id: "c", status: "archived", title: "历史项目" })];
  const ui = await mount(t, async path => Response.json(path === base ? { items } : path === detail ? item : { items: [] }), "#projects");
  assert.match(ui.host.textContent, /需要关注.*受阻：需要测试账号.*可能已过时.*验收 1\/2.*当前项目.*普通项目.*已归档/s);
  assert.doesNotMatch(ui.host.textContent, /小队|门禁|槽位|Squad|Slot|战情室|Codex/);
  await ui.click("注册流程");
  assert.match(ui.host.textContent, /待你决定.*需要测试账号.*已核对需求.*注册表单.*输入校验.*#12.*补齐测试.*项目目标.*优化注册体验/s);
  assert.match(ui.host.textContent, /暂时无法读取任务/);
  assert.doesNotMatch(ui.host.textContent, /还没有安排任务/);
  assert.equal(ui.host.querySelector(".pr-tracks a")?.getAttribute("rel"), "noopener noreferrer");
  assert.equal(ui.host.querySelectorAll('.pr-criterion [aria-label="已验收"]').length, 1);
  assert.equal(ui.host.querySelectorAll('.pr-criterion [aria-label="待验收"]').length, 1);
  assert.match(ui.host.textContent, /待复核.*#12 检查通过/s);
  assert.equal(ui.host.querySelector(".md h2")?.textContent, "流程说明");
  await ui.click("返回项目列表");
  assert.equal(window.location.hash, "#projects");
});

test("task renderer gets unmodified host rows and releases on replacement and navigation", async t => {
  const row = { id: 12, title: "核对样式", status: "running", owner: `${PROJECT_PLUGIN_ID}/alpha`, attempt: 2 };
  const item = project({ tasks: [row] });
  const mounts: unknown[][] = [];
  const released: number[] = [];
  const ui = await mount(t, async path => Response.json(path === detail ? item : { items: [] }), "#projects/alpha", {
    renderSubtasks(element, rows) {
      assert.ok(element.isConnected);
      const index = mounts.push(rows);
      return () => { released.push(index); };
    },
  });
  assert.deepEqual(mounts, [[row]]);
  assert.equal(ui.host.querySelector(".pr-task-text"), null);
  await ui.publish();
  assert.deepEqual(released, []);
  item.tasks = [{ ...row, status: "done" }];
  const update = { type: "plugin_event", plugin_id: PROJECT_PLUGIN_ID, event: "project_updated", droppable: false,
    payload: { project_id: "alpha" } } as const;
  await ui.publish({ ...update, payload: { project_id: "beta" } });
  await ui.publish({ ...update, plugin_id: "other-plugin" });
  assert.equal(mounts.length, 1);
  await ui.publish(update);
  assert.deepEqual(mounts, [[row], item.tasks]);
  assert.deepEqual(released, [1]);
  await ui.click("返回项目列表");
  assert.deepEqual(released, [1, 2]);
});

test("without task renderer, only text; Ask Neko stages a bounded, traceable draft and never posts", async t => {
  const composed: ComposeRequest[] = [];
  const calls: string[] = [];
  const item = project({ tasks: [{ id: 5, title: "流程走查", status: "done", prompt: "不展示任务指令" }],
    blocker: "需要账号\n\u0007", summary: "进度".repeat(300), workdirs: ["/private/work"] });
  const ui = await mount(t, async (path, options) => {
    calls.push(`${options?.method} ${path}`);
    return Response.json(path === detail ? item : { items: [] });
  }, "#projects/alpha", { chat: { async compose(payload) { composed.push(payload); } } });
  assert.match(ui.host.textContent, /#5 · 流程走查 · 已完成/);
  assert.doesNotMatch(ui.host.textContent, /不展示任务指令|private/);
  assert.equal(composed.length, 0);
  await ui.click("更多项目操作");
  await ui.click("问 Neko");
  const { quote, mode } = composed[0];
  assert.equal(mode, "preserve");
  assert.equal(quote?.label, "项目：注册流程");
  assert.equal(quote?.deep_link, "#projects/alpha");
  assert.equal(quote?.entity_ref, "project:alpha");
  assert.match(quote!.summary!, /受阻：需要账号/);
  assert.doesNotMatch(quote!.summary!, /[\n\u0007]|private/);
  assert.ok(quote!.summary!.length < 300);
  assert.deepEqual(calls, [`GET ${detail}`, `GET ${messages}`]);
});

test("pause, resume and confirmed archive patch only the displayed revision and lock chat", async t => {
  const item = project({ queued: 2, watch_status: "正在关注 1 条 Git 动态" });
  const writes: unknown[] = [];
  const ui = await mount(t, async (path, init) => {
    if (init?.method === "PATCH") {
      const body = JSON.parse(String(init.body));
      writes.push([path, body]);
      item.status = body.action === "pause" ? "paused" : body.action === "archive" ? "archived" : "idle";
      item.revision++;
    }
    return Response.json(path === detail ? item : { items: [] });
  });
  await ui.type("保留草稿");
  await ui.click("更多项目操作");
  await ui.click("暂停");
  assert.match(ui.host.textContent, /恢复后可继续/);
  assert.equal(ui.host.querySelector(".pr-compose"), null);
  await ui.click("更多项目操作");
  await ui.click("恢复");
  assert.equal(ui.host.querySelector("textarea")!.value, "保留草稿");
  await ui.click("更多项目操作");
  await ui.click("归档");
  assert.match(ui.host.textContent, /未处理的消息将不再回复.*后台任务不会自动停止.*停止关注关联的 Git 动态/);
  assert.equal(writes.length, 2);
  await ui.click("确认归档");
  assert.deepEqual(writes, [
    [detail, { expected_revision: 3, action: "pause" }],
    [detail, { expected_revision: 4, action: "resume" }],
    [detail, { expected_revision: 5, action: "archive" }],
  ]);
  assert.doesNotMatch(ui.host.textContent, /编辑文档|暂停|恢复|确认归档/);
  assert.equal(ui.host.querySelector("textarea"), null);
  assert.match(ui.host.textContent, /项目已归档，仅供查阅/);
  await ui.click("更多项目操作");
  await ui.click("恢复项目");
  assert.deepEqual(writes.at(-1), [detail, { expected_revision: 6, action: "unarchive" }]);
  assert.ok(ui.host.querySelector(".pr-compose"));
});

test("list archive and restore require separate confirmation without opening the room", async t => {
  const item = project({ watch_status: "正在关注 1 条 Git 动态" });
  const writes: unknown[] = [];
  const ui = await mount(t, async (path, init) => {
    if (init?.method === "PATCH") {
      const body = JSON.parse(String(init.body));
      writes.push([path, body]);
      item.status = body.action === "archive" ? "archived" : "idle";
      item.archived_at = now;
      item.revision++;
      return Response.json(item);
    }
    return Response.json({ items: [item] });
  }, "#projects");
  assert.equal(ui.host.querySelector("button button"), null);
  await ui.click("归档 注册流程");
  assert.equal(writes.length, 0);
  assert.match(ui.host.textContent, /停止关注 Git 动态/);
  await ui.click("确认归档");
  assert.match(ui.host.textContent, /归档于/);
  await ui.click("恢复 注册流程");
  await ui.click("确认恢复");
  assert.deepEqual(writes, [
    [detail, { expected_revision: 3, action: "archive" }],
    [detail, { expected_revision: 4, action: "unarchive" }],
  ]);
  assert.equal(window.location.hash, "#projects");
});

test("organize selects quiet projects, skips running rows and retains conflicts", async t => {
  const items = [project(), project({ id: "beta", title: "测试项目" }),
    project({ id: "watch", title: "关注项目", watch_status: "正在关注 1 条 Git 动态" }),
    project({ id: "run", title: "运行项目", status: "running" }),
    project({ id: "wait", title: "受阻项目", blocker: "缺少权限" })];
  const writes: unknown[] = [];
  const ui = await mount(t, async (path, init) => {
    if (init?.method === "POST") {
      writes.push([path, JSON.parse(String(init.body))]);
      items[0].status = "archived";
      items[1].revision++;
      return Response.json({ archived: ["alpha"], skipped: [{ project_id: "beta", reason: "conflict", message: "已更新" }] });
    }
    return Response.json({ items });
  }, "#projects");
  assert.equal(ui.host.querySelectorAll(".pr-row-archive").length, 3);
  await ui.click("整理");
  assert.ok(ui.button("运行项目").disabled);
  await ui.click("选本轮结束");
  assert.equal(ui.button("关注项目").getAttribute("aria-checked"), "false");
  assert.equal(ui.button("受阻项目").getAttribute("aria-checked"), "false");
  await ui.click("归档所选 (2)");
  assert.equal(writes.length, 0);
  assert.doesNotMatch(ui.host.textContent, /裂变|槽位|旁路|墓碑|投影|闭环/);
  await ui.click("确认归档");
  assert.deepEqual(writes, [[base + "/archive", { items: [
    { project_id: "alpha", expected_revision: 3 }, { project_id: "beta", expected_revision: 3 },
  ] }]]);
  assert.match(ui.host.textContent, /已归档 1 个项目。1 个项目有变化/);
  assert.equal(ui.button("测试项目").getAttribute("aria-checked"), "true");
  await ui.click("测试项目");
  assert.ok(ui.button("归档所选 (0)").disabled);
});

test("document conflict refreshes without losing edits or blindly overwriting concurrent changes", async t => {
  const item = project({ document: "原文" });
  const writes: unknown[] = [];
  const ui = await mount(t, async (path, init) => {
    if (init?.method === "PATCH") {
      const body = JSON.parse(String(init.body));
      writes.push([path, body]);
      item.revision++;
      if (writes.length === 1) {
        item.document = "负责人补充";
        return Response.json({ detail: "项目已更新" }, { status: 409 });
      }
      item.document = body.document;
    }
    return Response.json(path === detail ? item : { items: [] });
  });
  await ui.click("编辑文档");
  await ui.type("我的内容", ".pr-editor");
  await ui.click("保存文档");
  assert.match(ui.host.textContent, /文档已更新.*负责人补充/s);
  assert.equal(ui.host.querySelector(".pr-editor")!.value, "我的内容");
  assert.equal(ui.button("保存文档").disabled, true);
  await ui.type("合并后内容", ".pr-editor");
  await ui.click("已核对，保留草稿");
  await ui.click("保存文档");
  assert.deepEqual(writes, [[detail, { expected_revision: 3, document: "我的内容" }],
    [detail, { expected_revision: 4, document: "合并后内容" }]]);
  assert.equal(ui.host.querySelector(".pr-editor"), null);
  assert.match(ui.host.textContent, /合并后内容/);
});

test("only server messages appear; project draft and request ID survive a failed send", async t => {
  const storage = createPluginStorage(PROJECT_PLUGIN_ID, window.localStorage);
  const draft = "neko.projects.draft.alpha";
  await storage.set(draft, "之前的草稿");
  const rows: ProjectMessage[] = [{ id: 8, role: "assistant", text: "**检查完毕**", status: "done", created_at: now }];
  const writes: { request_id: string; text: string }[] = [];
  const ui = await mount(t, async (path, init) => {
    if (path === detail) return Response.json(project());
    if (path !== messages) throw Error("Unexpected route");
    if (init?.method === "POST") {
      writes.push(JSON.parse(String(init.body)));
      if (writes.length === 1) return Response.json({ detail: "暂时无法发送" }, { status: 503 });
      rows.push({ id: 9, role: "user", text: "服务端记录", status: "queued", created_at: now });
      return Response.json({ accepted: true });
    }
    return Response.json({ items: rows });
  }, "#projects/alpha", { storage });
  assert.equal(ui.host.querySelector(".pr-message strong")?.textContent, "检查完毕");
  assert.equal(ui.host.querySelector("textarea")!.value, "之前的草稿");
  await ui.type("  请继续  ");
  await ui.click("发送");
  assert.match(ui.host.textContent, /暂时无法发送/);
  assert.equal(ui.host.querySelectorAll(".pr-message").length, 1);
  assert.equal(await storage.get(draft), "  请继续  ");
  await ui.click("发送");
  assert.equal(await storage.get(draft), null);
  assert.match(writes[0].request_id, uuid);
  assert.deepEqual(writes[0], { text: "请继续", request_id: writes[0].request_id });
  assert.deepEqual(writes[1], writes[0]);
  assert.equal(ui.host.querySelectorAll(".pr-message").length, 2);
  assert.match(ui.host.textContent, /排队中.*服务端记录/);
  assert.doesNotMatch(ui.host.textContent, /问 Neko/);
});

test("task results are human-readable system records; external links and user text keep their source", async t => {
  const text = "任务遇到阻碍：#21（第 2 次，受阻）\n等待确认";
  const items = [
    { id: 1, role: "system", text, status: "done", created_at: now },
    { id: 2, role: "system", text: "[Git 更新] [核对变更](https://example.org/pull/2)", status: "done", created_at: now },
    { id: 3, role: "user", text, status: "done", created_at: now },
  ];
  const ui = await mount(t, async path => Response.json(path === detail ? project() : { items }));
  const records = ui.host.querySelectorAll('[data-role="system"]');
  assert.match(records[0].textContent, /项目动态.*任务遇到阻碍：#21（第 2 次，受阻）.*等待确认/s);
  assert.equal(records[1].querySelector("a")?.getAttribute("href"), "https://example.org/pull/2");
  assert.equal(ui.host.querySelector('[data-role="user"] p')?.textContent, text);
});

test("a failed refresh flags the existing snapshot and blocks changes until a successful read", async t => {
  let offline = false;
  let current = project();
  const ui = await mount(t, async path => {
    if (path === messages) return Response.json({ items: [] });
    if (offline) return Response.json({ detail: "暂时无法读取" }, { status: 503 });
    return Response.json(current);
  });
  offline = true;
  await ui.publish();
  await ui.click("更多项目操作");
  assert.equal(ui.button("暂停").disabled, true);
  assert.match(ui.host.textContent, /可能已过时.*暂时无法读取/);
  offline = false;
  current = project({ status: "paused", revision: 4 });
  await ui.click("刷新项目");
  await ui.click("更多项目操作");
  assert.equal(ui.button("恢复").disabled, false);
  current = project({ revision: 3 });
  await ui.publish();
  assert.match(ui.host.textContent, /已暂停/);
});

test("aborts superseded loads and never rolls back the displayed project on late responses", async t => {
  const slow = Promise.withResolvers<Response>();
  let signal: AbortSignal | null | undefined;
  const ui = await mount(t, async (path, init) => {
    if (path === messages) return Response.json({ items: [] });
    if (!signal) {
      signal = init?.signal;
      return slow.promise;
    }
    return Response.json(project({ title: "更新后" }));
  });
  await ui.publish();
  assert.ok(signal?.aborted);
  await act(async () => { slow.resolve(Response.json(project({ title: "旧标题" }))); });
  assert.match(ui.host.textContent, /更新后/);
  assert.doesNotMatch(ui.host.textContent, /旧标题/);
});

test("MixCode tracks only display verified matches, never infer acceptance from Git", async t => {
  const watch = { ref_key: "gitlab:git.example:mix/backend:mr:485", title: "切换依赖", last_state: "opened",
    last_ci_status: "failed", checked_at: now, check_failed: true };
  const item = project({
    tracks: [{ title: "换包", note: "等待上游合入", task_ids: [5], refs: ["backend!485"] },
      { title: "核对", note: "", task_ids: [], refs: ["[查看](https://git.example/mix/backend/-/merge_requests/485)"] }],
    tasks: [{ id: 5, status: "done", delivery_status: "partial" }],
    criteria: [{ text: "发布验收", verified: false, evidence: "" }],
    monitoring: { total: 2, automatic: false, items: [watch, { ...watch, ref_key: "gitlab:git.example:other/backend:mr:485" }] },
  });
  const ui = await mount(t, async path => Response.json(path === detail ? item : { items: [] }));
  const tracks = ui.host.querySelectorAll(".pr-tracks > li");
  assert.match(tracks[0].textContent, /等待上游合入.*#5 部分完成.*backend!485/s);
  assert.equal(tracks[0].querySelector(".pr-git"), null);
  assert.match(tracks[1].textContent, /CI 失败.*检查失败/s);
  assert.match(ui.host.textContent, /后台检查已关闭/);
  Object.assign(watch, { last_ci_status: "success", last_state: "merged", check_failed: false });
  await ui.publish();
  assert.match(tracks[1].textContent, /已合入.*CI 通过/s);
  assert.doesNotMatch(tracks[1].textContent, /检查失败/);
  assert.equal(ui.host.querySelectorAll('[aria-label="待验收"]').length, 1);
});

test("project progress is scoped to the active turn and Git cards use only structured input", async t => {
  const item = project({ status: "running", active: { message_id: 2, started_at: now, title: "读取项目" } });
  let requests = 0;
  const ui = await mount(t, async path => {
    requests++;
    return Response.json(path === detail ? item : { items: [
      { id: 2, role: "system", status: "running", text: "internal instructions", created_at: now, changes: [
        { ref: "gitlab:git.example:mix/backend:mr:485", kind: "mr_merged", text: "可以核对依赖" },
        { ref: "javascript:alert(1)", text: "无链接" },
      ] },
    ] });
  });
  assert.match(ui.host.textContent, /读取项目.*Git 协作动态.*已合入.*可以核对依赖/s);
  assert.doesNotMatch(ui.host.textContent, /internal instructions/);
  assert.equal(ui.host.querySelectorAll(".pr-change a").length, 1);
  assert.equal(ui.host.querySelector(".pr-change a")?.getAttribute("href"), "https://git.example/mix/backend/-/merge_requests/485");
  const step = (project_id: string, message_id: number) => ui.publish({ type: "plugin_event",
    plugin_id: PROJECT_PLUGIN_ID, event: "project_progress", droppable: true, payload: { project_id, message_id, title: "核对测试" } });
  await step("other", 2);
  await step("alpha", 1);
  assert.doesNotMatch(ui.host.textContent, /核对测试/);
  await step("alpha", 2);
  assert.match(ui.host.textContent, /核对测试/);
  assert.equal(requests, 2);
  Object.assign(item, { status: "idle", active: null });
  await ui.publish();
  await step("alpha", 2);
  assert.doesNotMatch(ui.host.textContent, /核对测试/);
});

test("older messages are requested on demand and incremental reads preserve recent messages", async t => {
  const calls: string[] = [];
  const ui = await mount(t, async path => {
    if (path === detail) return Response.json(project());
    calls.push(path);
    const row = (id: number) => ({ id, role: "assistant", status: "done", text: "记录 " + id, created_at: now });
    if (path === messages) return Response.json({ items: [row(51)], has_more: true });
    if (path === messages + "?before=51") return Response.json({ items: [row(40)], has_more: false });
    if (path === messages + "?after=51") return Response.json({ items: [row(52)], has_more: false });
    throw Error("Unexpected request");
  });
  await ui.click("查看更早消息");
  assert.match(ui.host.textContent, /记录 40/);
  await ui.click("返回最新消息");
  assert.match(ui.host.textContent, /记录 51.*记录 52/s);
  assert.equal(calls.length, 3);
});

test("optional work directories can be reordered and removed without modifying the conversation", async t => {
  const writes: Record<string, unknown>[] = [];
  let current = project({ workdirs: ["/app", "/sdk"] });
  const ui = await mount(t, async (path, init) => {
    if (path === messages) return Response.json({ items: [] });
    if (init?.method === "PATCH") {
      const body = JSON.parse(String(init.body));
      writes.push(body);
      current = { ...current, revision: current.revision + 1, workdirs: body.workdirs };
    }
    return Response.json(current);
  });
  await ui.click("更多项目操作");
  await ui.click("工作目录");
  await ui.click("设为默认");
  await ui.click("移除目录 2");
  await ui.click("添加工作目录");
  await ui.type("/web", 'dialog input[aria-label="工作目录 2"]');
  await ui.click("保存目录");
  assert.deepEqual(writes, [{ expected_revision: 3, workdirs: ["/sdk", "/web"] }]);
  await ui.click("更多项目操作");
  await ui.click("工作目录");
  await ui.click("移除目录 2");
  await ui.click("移除目录 1");
  await ui.click("保存目录");
  assert.deepEqual(writes[1], { expected_revision: 4, workdirs: [] });
});

test("changing a directory after failed creation gives the new request a fresh id", async t => {
  const writes: {request_id: string; workdirs: string[]}[] = [];
  const ui = await mount(t, async (_path, init) => {
    if (init?.method !== "POST") return Response.json({ items: [] });
    writes.push(JSON.parse(String(init.body)));
    return Response.json({detail: "目录不可用"}, {status: 422});
  }, "#projects");
  await ui.click("新建项目");
  await ui.type("新工作", 'dialog textarea[name="goal"]');
  await ui.click("添加工作目录");
  await ui.type("/old", "dialog input");
  await ui.click("创建项目");
  await ui.type("/new", "dialog input");
  await ui.click("创建项目");
  assert.deepEqual(writes[1].workdirs, ["/new"]);
  assert.notEqual(writes[0].request_id, writes[1].request_id);
});

test("Codex links are explicit, show text only and disappear on removal", async t => {
  const sid = "01a22222-1122-7788-8888-012345678abc";
  const pending = Promise.withResolvers<Response>();
  let item = project();
  const ui = await mount(t, async (path, init) => {
    if (path === messages) return Response.json({ items: [] });
    if (path === detail + "?codex_session_id=" + sid)
      return Response.json({ next_before: 7, messages: [{ role: "assistant", text: "参考材料 <script>abc</script>" }] });
    if (path === detail + "?codex_session_id=" + sid + "&before=7") return pending.promise;
    assert.equal(path, detail);
    if (init?.method === "PATCH") {
      const body = JSON.parse(String(init.body));
      assert.equal(body.expected_revision, item.revision);
      item = { ...item, revision: item.revision + 1, codex_sessions: body.codex_sessions };
    }
    return Response.json(item);
  });
  const url = "codex://threads/" + sid.toUpperCase();
  assert.equal(codexSessionId(url), sid);
  assert.equal(codexSessionId(url + "/extra"), "");
  await ui.type("Codex " + url + " 还有 " + sid.replace("abc", "def"));
  assert.doesNotMatch(ui.host.textContent, /关联此 Codex 会话/);
  await ui.type("查阅 " + url);
  await ui.click("关联此 Codex 会话");
  assert.match(ui.host.querySelector("dialog")!.textContent, /注册流程.*alpha/);
  assert.equal(ui.host.querySelector("dialog input")!.value, sid);
  assert.equal(item.codex_sessions, undefined);
  await ui.click("关联会话");
  assert.deepEqual(item.codex_sessions, [sid]);
  assert.match(ui.host.textContent, /参考材料/);
  assert.equal(ui.host.querySelector("script"), null);
  item = { ...item, codex_access_denied: true };
  await ui.publish();
  assert.doesNotMatch(ui.host.textContent, /参考材料/);
  item = { ...item, codex_access_denied: false };
  await ui.publish();
  await ui.click("查阅对话");
  await ui.click("查看更早内容");
  await ui.click("解除关联");
  await act(async () => {
    pending.resolve(Response.json({ messages: [{ role: "user", text: "参考材料" }] }));
  });
  assert.deepEqual(item.codex_sessions, []);
  assert.doesNotMatch(ui.host.textContent, /参考材料/);
});

test("review acknowledges only the selected interrupted message", async t => {
  const requests: unknown[] = [];
  const item = project({ status: "running", checks: [
    { message_id: 7, label: "更新项目资料", location: "项目资料", message: "记录检查结果" }
  ] });
  const ui = await mount(t, async (path, init) => {
    if (path === detail) return Response.json(item);
    if (init?.method === "POST") requests.push([path, JSON.parse(String(init.body))]);
    return Response.json({ items: [] });
  });
  await ui.click("核对操作");
  assert.match(ui.host.querySelector("dialog")!.textContent, /记录检查结果/);
  await ui.click("稍后核对");
  assert.equal(requests.length, 0);
  await ui.click("核对操作");
  await ui.click("已核对");
  assert.deepEqual(requests, [[detail + "/messages/7/review", {}]]);
});

test("quota recovery opens the model picker and restores only an empty draft without sending", async t => {
  const current = { provider: "codex", model: "gateway/current" };
  const writes: string[] = [];
  const ui = await mount(t, async (path, init) => {
    if (init?.method === "POST") writes.push(path);
    if (path === detail) return Response.json(project({ status: "failed" }));
    return Response.json({ items: [
      { id: 1, role: "system", status: "done", task_receipt: true, text: "后台报告", created_at: now },
      { id: 2, role: "assistant", status: "failed", owner_route: { ...current, failure_kind: "quota_exhausted" },
        text: "当前模型的额度已用完。", retry_text: "核对未完成的要求", created_at: now },
    ] });
  }, "#projects/alpha", undefined, async (path, init) => {
    if (init?.method === "PATCH") writes.push(path);
    return Response.json({ revision: 1, global_default: current, global_availability: "available",
      items: [{ ...current, label: "current", efforts: [] }] });
  });
  assert.equal(ui.host.querySelector("details.pr-original")?.open, false);
  await ui.type("我的草稿");
  assert.doesNotMatch(ui.host.textContent, /切换模型并继续/);
  await ui.type("");
  await ui.click("切换模型并继续");
  assert.equal(ui.host.querySelector(".pr-compose textarea")!.value, "核对未完成的要求");
  assert.ok(ui.host.querySelector(".pr-model-list"));
  assert.deepEqual(writes, []);
});

test("live replies are per-turn, quoting preserves the draft and never sends on click", async t => {
  let item = project({ status: "running", active: { message_id: 2, started_at: now, title: "读取" } });
  const sent: string[] = [];
  const ui = await mount(t, async (path, init) => {
    if (path === detail) return Response.json(item);
    if (init?.method === "POST") sent.push(JSON.parse(String(init.body)).text);
    return Response.json({ items: [{ id: 1, role: "assistant", text: "已有结果", status: "done", created_at: now }] });
  });
  const preview = (id: number) => ui.publish({ type: "plugin_event", plugin_id: PROJECT_PLUGIN_ID,
    event: "project_preview", droppable: true, payload: { project_id: "alpha", message_id: id, preview: "核实中" } });
  await preview(1);
  assert.doesNotMatch(ui.host.textContent, /核实中/);
  await preview(2);
  assert.match(ui.host.textContent, /核实中/);
  await ui.publish({ type: "plugin_event", plugin_id: PROJECT_PLUGIN_ID,
    event: "project_preview", payload: { project_id: "alpha", message_id: 2, preview: "" } });
  assert.doesNotMatch(ui.host.textContent, /核实中/);
  item = project({ status: "failed" });
  await ui.publish();
  await preview(2);
  assert.doesNotMatch(ui.host.textContent, /核实中|负责人正在处理/);
  assert.match(ui.host.textContent, /本轮处理失败/);
  await ui.type("继续");
  await ui.click("引用助手回复");
  assert.equal(sent.length, 0);
  await ui.click("发送");
  assert.match(sent[0], /已有结果[\s\S]*继续/);
});

test("document headings, long handoffs and monitor health stay separate", async t => {
  const item = project({ goal: "第一句。".repeat(55), document: "设计约定\n不自动合并\n\n来源\n参考资料链接",
    watch_status: "正在关注 1 条 Git 动态",
    monitoring: { total: 1, automatic: true, items: [{ ref_key: "github:github.com:a/b:pr:1",
      title: "变更", last_state: "open", checked_at: new Date().toISOString() }] } });
  const ui = await mount(t, async path => Response.json(path === detail ? item : { items: [
    { id: 1, initial: true, text: item.goal, role: "user", status: "done", created_at: now },
  ] }));
  assert.equal(ui.host.querySelectorAll(".pr-document .md-h").length, 2);
  assert.equal(ui.host.querySelectorAll("details.pr-original").length, 1);
  assert.match(ui.host.textContent, /正在关注 1 条/);
  await ui.click("编辑文档");
  assert.equal(ui.host.querySelector(".pr-editor")!.value, item.document);
  await ui.type("## 里程碑", ".pr-editor");
  await ui.click("预览");
  assert.match(ui.host.textContent, /里程碑/);
});


test("overview uses existing sources and tasks, exposes exceptions and never infers monitoring from text", async t => {
  const checked = new Date().toISOString();
  const item = project({
    summary: "等待反馈。已交付两份材料。", tracks: [
      { title: "设计稿 · 入口", note: "已交付", refs: ["https://example.org/design"], task_ids: [] },
      { title: "说明文档", note: "整理中", refs: ["https://user:pass@example.org/private"], task_ids: [5] },
    ], tasks: [{ id: 5, status: "waiting_auth" }],
  });
  const ui = await mount(t, async path => Response.json(path === detail ? item : { items: [] }));
  const overview = ui.host.querySelector(".pr-overview")!;
  assert.equal(overview.querySelector("h4")?.textContent, "等待反馈。");
  assert.equal(overview.querySelector(".pr-badge"), null);
  assert.equal(overview.querySelector(".pr-linked > a")?.getAttribute("href"), "https://example.org/design");
  assert.equal(overview.querySelectorAll(".pr-linked").length, 1);
  assert.match(overview.querySelectorAll(".pr-track-line")[1].textContent, /等待授权/);
  item.monitoring = { automatic: true, total: 1, items: [
    { ref_key: "github:github.com:a/b:mr:1", title: "核对", checked_at: checked, last_state: "opened" },
  ] };
  await ui.publish();
  assert.equal(overview.querySelector(".pr-badge")?.textContent, "自动跟进中");
  item.monitoring.items[0].check_failed = true;
  await ui.publish();
  assert.equal(overview.querySelector(".pr-badge"), null);
  assert.ok(overview.querySelector(".pr-other[open]"));
  item.blocker = "确认发布范围";
  await ui.publish();
  assert.equal(overview.querySelector(".pr-badge")?.textContent, "待你决定");
});

test("owner model changes affect the next turn, preserve full IDs and refresh on conflict", async t => {
  const global = { provider: "codex", model: "default" };
  const choice = { provider: "codex", model: "provider/channel/family/model" };
  const current = { ...global, mode: "global" as const, route_revision: 0 };
  const active = { message_id: 3, started_at: now, title: "", owner_route: current };
  const assistant = { id: 1, role: "assistant", text: "回复", created_at: now, status: "done" };
  let revision = 0;
  let override: typeof choice | null = null;
  const writes: unknown[] = [];
  const ui = await mount(t, async path => Response.json(path === detail ? project({ status: "running", active })
    : { items: [assistant, { ...assistant, id: 2, owner_route: current }] }), "#projects/alpha", undefined,
    async (path, init) => {
      assert.equal(path, detail + "/owner-route");
      if (init?.method === "PATCH") {
        const body = JSON.parse(String(init.body));
        writes.push(body);
        revision++;
        if (revision === 2) return Response.json({}, { status: 409 });
        override = body.route;
      }
      return Response.json({ revision, override, global_default: global, global_availability: "available",
        items: [{ ...choice, label: "custom", efforts: ["medium", "high"] }] });
    });
  const choose = async (value: string) => {
    await act(async () => ui.host.querySelector("button[aria-label=项目负责人模型]")!.click());
    await act(async () => ui.host.querySelectorAll(".pr-model-list button")[value === "global" ? 0 : 1].click());
  };
  assert.equal(ui.host.querySelectorAll(".pr-route-tag").length, 1);
  await choose("0");
  assert.match(ui.host.textContent, /本轮请求目标 · 跟随全局 · codex · default/);
  assert.match(ui.host.textContent, /本轮不变，下一轮生效/);
  await act(async () => ui.host.querySelector("button[aria-label=项目负责人模型]")!.click());
  await act(async () => ui.host.querySelectorAll(".pr-levels button")[1].click());
  assert.match(ui.host.textContent, /其他窗口已修改/);
  await choose("global");
  assert.deepEqual(writes, [{ expected_revision: 0, route: choice },
    { expected_revision: 1, route: { ...choice, effort: "medium" } }, { expected_revision: 2, route: null }]);
});

test("project messages cannot grant themselves local tools", async t => {
  const writes: { text: string; owner_tools?: boolean }[] = [];
  const ui = await mount(t, async (path, init) => {
    if (path === detail) return Response.json(project({ owner_tools_available: true }));
    if (path !== messages) throw Error("Unexpected route");
    if (init?.method === "POST") {
      writes.push(JSON.parse(String(init.body)));
      return Response.json({ accepted: true });
    }
    return Response.json({ items: [] });
  });
  assert.equal(ui.host.querySelector(".pr-local-tools"), null);
  await ui.type("只核对");
  await ui.click("发送");
  assert.equal(writes[0].owner_tools, undefined);
  await ui.type("执行检查");
  await ui.click("发送");
  assert.equal(writes[1].owner_tools, undefined);
});
