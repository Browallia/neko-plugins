import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { createRequire, isBuiltin, registerHooks } from "node:module";
import path from "node:path";
import test, { type TestContext } from "node:test";
import { pathToFileURL } from "node:url";
import {
  createOptimisticMessage, createProjectsClient, groupProjectsForInbox, messageKey, ProjectRequestError,
  parseProjectHash, projectHash, readProjectDraft, reconcileMessages, saveProjectDraft,
  type CodexImportCandidate, type CodexImportPayload, type ProjectApi, type ProjectEvent, type ProjectMessage,
  type ProjectRoomDetail, type ProjectSummary, type SlotView,
} from "../plugins/neko-plugin-dev-projects/ui_src/projects-client.ts";

import type { ComposeRequest, HostBridge, ScopedEvent as AppEvent } from "../plugins/neko-plugin-dev-projects/ui_src/workbench-bridge.d.ts";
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
  window, document: window.document, localStorage: window.localStorage, FormData: window.FormData,
  IS_REACT_ACT_ENVIRONMENT: true,
});
const { createRoot } = await import("react-dom/client");
const ReactMod = await import("react");
const { act, createElement, useRef, useState } = ReactMod;
const jsxRuntimeMod = await import("react/jsx-runtime");
const { initialView, useAppHistory } = await import(hostSource("hooks/use-plugin-history.ts"));
const { CatThinking } = await import(hostSource("components/cat-thinking.tsx"));
const { QuoteBlock, QuoteButton, ToolChips } = await import(hostSource("components/chat-blocks.tsx"));
const { DecisionCard, cleanStreamingDecisionText } = await import(hostSource("components/decision-card.tsx"));
const { Markdown } = await import(hostSource("components/markdown.tsx"));
const { DialogClose, dismissDialog, ModalDialog, SheetHandle } = await import(hostSource("components/modal-dialog.tsx"));
const { createWorkbench } = await import("../plugins/neko-plugin-dev-projects/ui/workbench.js");
const ProjectsPanel = createWorkbench({
  React: ReactMod,
  jsxRuntime: jsxRuntimeMod,
  ui: { CatThinking, QuoteBlock, QuoteButton, ToolChips, DecisionCard, cleanStreamingDecisionText, Markdown, ModalDialog, DialogClose, SheetHandle, dismissDialog },
});
const routes = [{ route_hash: "#projects" }];
const { OpenMarkdownArtifact } = await import(hostSource("components/artifact-links.tsx"));
const { MarkdownArtifactPreview } = await import(hostSource("components/markdown-artifact-preview.tsx"));
loader.deregister();

function summary(id: string, lifecycle: ProjectSummary["lifecycle"] = "active"): ProjectSummary {
  return {
    id, lifecycle, title: id, slug: id, repo_path: "/tmp/repo", repo_name: "repo", default_branch: "main",
    integration_branch: "neko/proj/" + id, archived_at: lifecycle === "archived" ? "today" : null,
    anchor_thread_id: null, anchor_provider: "codex", anchor_model: "default", revision: 3,
    attention_summary: "", criteria_progress: { verified: 1, total: 2 }, slot_pulse: [], updated_at: "today",
  };
}
function room(id = "alpha"): ProjectRoomDetail {
  return {
    summary: summary(id),
    state: { revision: 3, intent: "迁移", contracts: ["保持接口"], criteria: [], invariants: [], open_blockers: [], active_gate: null },
    slots: [],
  };
}
const base: ProjectMessage = {
  id: 1, text: "开工", created_at: "today", role: "user", request_id: "rid", status: "queued", activities: [],
};
const delta = {
  type: "project_message_delta" as const, project_id: "alpha", slot_id: null, request_id: "rid",
  message_id: 2, seq: 1, delta: "开始",
};
const json = (data: unknown) => Response.json(data);
const snapshotPath = "plugins/neko-plugin-dev-projects/api/projects/alpha?refresh=false";
const scanPath = "plugins/neko-plugin-dev-projects/api/projects/alpha?refresh=true";
const isDetail = (path: string) => path === snapshotPath || path === scanPath;

test("inbox keeps backend ordering, grouping idle with active", () => {
  const items = [summary("a"), summary("b", "archived"), summary("c", "needs_you"), summary("d", "idle"), summary("e", "exception")];
  assert.deepEqual(groupProjectsForInbox(items), {
    needsYou: [items[2]], exceptions: [items[4]], active: [items[0], items[3]], archived: [items[1]],
  });
});

test("optimistic, echoed, running and final messages share stable keys only within a role", () => {
  const local = createOptimisticMessage("开工", "rid");
  assert.equal(local.status, "sending");
  const live = reconcileMessages([local], delta);
  assert.equal(live.length, 2);
  assert.equal(messageKey(local), messageKey(base));
  const echoed = reconcileMessages(live, [base, base]);
  assert.deepEqual(echoed[0], base);
  const streamed = reconcileMessages(reconcileMessages(echoed, { ...delta, seq: 2, delta: "了" }), delta);
  const assistant = { ...base, id: 2, role: "assistant" as const, text: "", status: "running" as const };
  assert.equal(reconcileMessages(streamed, assistant)[1].text, "开始了");
  const done = { ...assistant, status: "done" as const, text: "完成" };
  const final = reconcileMessages(streamed, done);
  assert.deepEqual(reconcileMessages(final, delta), [base, done]);
  assert.deepEqual(reconcileMessages(final, [assistant, { ...local, status: "failed" }]), [base, done]);
  assert.equal(reconcileMessages([], [{ ...base, id: 3, request_id: null }, { ...base, id: 4, request_id: null }]).length, 2);
});

test("legacy draft storage remains available when there is no bridge", async t => {
  await saveProjectDraft("a", " 保留空白 ");
  await saveProjectDraft("b", "另一条");
  await saveProjectDraft("b", "");
  assert.equal(await readProjectDraft("b"), "");
  assert.equal(await readProjectDraft("a"), " 保留空白 ");
  t.mock.method(localStorage, "setItem", () => { throw Error("quota"); });
  await assert.rejects(saveProjectDraft("a", "x"), /quota/);
});

test("injected api gets relative routes, escaped cursors, revision guards and structured conflicts", async () => {
  const calls: [string, string, unknown][] = [];
  const client = createProjectsClient(async (path, options) => {
    calls.push([path, options?.method ?? "GET", options?.body && JSON.parse(String(options.body))]);
    if (path.endsWith("/state")) return Response.json({ detail: { current: room(), message: "冲突" } }, { status: 409 });
    return json({});
  });
  await client.messages("alpha", "a+b?/");
  await client.dispatch("alpha", { expected_revision: 3, slots: [{ slot_id: "ui", task: "test", continuity: "clean" }] });
  await client.desktopSidebar();
  await assert.rejects(client.update("alpha", { expected_revision: 2, archive: true }),
    e => e instanceof ProjectRequestError && e.status === 409 && e.current?.state.revision === 3 && e.message === "冲突");
  assert.throws(() => client.integrate("alpha", "ui", { expected_revision: 0.5 }));
  for (const path of ["../a", "ui/../secret", "/etc/passwd", "C:\\test", "a\0b", ""]) {
    assert.throws(() => client.diff("alpha", "ui", path));
  }
  assert.deepEqual(calls, [
    ["plugins/neko-plugin-dev-projects/api/projects/alpha/messages?cursor=a%2Bb%3F%2F&limit=12", "GET", undefined],
    ["plugins/neko-plugin-dev-projects/api/projects/alpha/slots", "POST", { expected_revision: 3, slots: [{ slot_id: "ui", task: "test", continuity: "clean" }] }],
    ["plugins/neko-plugin-dev-projects/api/projects/desktop-sidebar", "GET", undefined],
    ["plugins/neko-plugin-dev-projects/api/projects/alpha/state", "PATCH", { expected_revision: 2, archive: true }],
  ]);
});

async function mount(t: TestContext, api: ProjectApi, hash = "#projects",
  readArtifact?: Parameters<typeof MarkdownArtifactPreview>[0]["read"], bridge?: Pick<HostBridge, "chat" | "storage" | "ui">) {
  window.localStorage.clear();
  window.history.replaceState(null, "", "/" + hash);
  const host = window.document.createElement("div");
  window.document.body.append(host);
  const root = createRoot(host);
  type Update = ProjectEvent | { type: "sync" };
  const listeners = new Set<(event: AppEvent) => void>();
  const subscribeEvents = (fn: (event: AppEvent) => void) => {
    listeners.add(fn);
    return () => listeners.delete(fn);
  };
  t.after(() => {
    act(() => root.unmount());
    host.remove();
    assert.equal(listeners.size, 0);
  });
  function RoutedProjects() {
    const [view, setView] = useState<string>(() => initialView(window.location.hash, routes));
    const navigation = useAppHistory(view, useRef(null), setView, routes);
    const [path, open] = useState("");
    const panel = view === "#projects" ? createElement(ProjectsPanel, {
      api, subscribeEvents, bridge, routeHash: view, hash: navigation.workspaceHash, writeHash: navigation.writeWorkspaceHash,
    }) : view;
    if (!readArtifact) return panel;
    return createElement(OpenMarkdownArtifact.Provider, { value: open }, panel,
      path && createElement(MarkdownArtifactPreview, { key: path, path, read: readArtifact, close: () => open("") }));
  }
  await act(async () => { root.render(createElement(RoutedProjects)); });
  return {
    host,
    publish: (event: Update, plugin_id = "neko-plugin-dev-projects") => act(async () => {
      const { type, ...payload } = event;
      const frame: AppEvent = type === "sync" ? { type } : {
        type: "plugin_event", plugin_id, event: type, payload, droppable: type === "project_message_delta",
      };
      for (const fn of listeners) fn(frame);
    }),
    click: (text: string) => act(async () => {
      const buttons = [...host.querySelectorAll("button")];
      const button = buttons.find(b => b.getAttribute("aria-label") === text || b.textContent.trim() === text)
        ?? buttons.find(b => b.textContent.includes(text));
      assert.ok(button, "missing button " + text + " in " + host.textContent);
      button.click();
    }),
    type: (selector: string, text: string) => act(async () => {
      const input = host.querySelector(selector)!;
      const descriptor = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(input), "value")!;
      descriptor.set!.call(input, text);
      input.dispatchEvent(new window.Event("input", { bubbles: true }));
    }),
  };
}

const draftKey = "neko.projects.draft.alpha";
function bridgeFixture() {
  const composed: ComposeRequest[] = [];
  const toasts: [string, string | undefined][] = [];
  const drafts = new Map<string, string>();
  const bridge: Pick<HostBridge, "chat" | "storage" | "ui"> = {
    chat: { async compose(payload) { composed.push(payload); } },
    storage: {
      async get(key) { return drafts.get(key) ?? null; },
      async set(key, value) { drafts.set(key, value); },
      async remove(key) { drafts.delete(key); },
    },
    ui: {
      async toast(message, tone) { toasts.push([message, tone]); },
      async copyText() {}, async openView() {},
    },
  };
  return { bridge, composed, drafts, toasts };
}

function roomApi(project: ProjectRoomDetail, writes: string[] = []): ProjectApi {
  return async (path, init) => {
    if (init?.method && init.method !== "GET") writes.push(path);
    if (isDetail(path)) return json(project);
    if (path.endsWith("/alpha/messages")) return json({ message: base });
    if (path.includes("/messages?")) return json({ messages: [], run_state: "idle", next_cursor: null });
    return json({ items: [project.summary] });
  };
}

test("room and Gate Ask Neko stage scoped quotes, preserve drafts and never send or resolve", async t => {
  const fixture = bridgeFixture();
  const project = room();
  project.summary.title = "Phase 3";
  project.state.intent = "对齐宿主契约\n" + "界".repeat(260);
  project.state.active_gate = {
    id: "g1", status: "open", options: [], question: "是否需要补证据？\u0007\n再检查构建。" + "界".repeat(400),
    kind: "plan", title: "接口定稿", recommended_option_id: null, resolution_text: null, opened_at: "today", resolved_at: null,
  };
  const writes: string[] = [];
  const ui = await mount(t, roomApi(project, writes), "#projects/alpha", undefined, fixture.bridge);
  assert.deepEqual(fixture.composed, []);
  await ui.click("问 Neko");
  await ui.click("带门禁问 Neko");
  assert.deepEqual(writes, []);
  assert.deepEqual(fixture.composed.map(({ mode, quote }) => [mode, quote?.label, quote?.deep_link, quote?.entity_ref]), [
    ["preserve", "项目：Phase 3", "#projects/alpha", "project:alpha"],
    ["preserve", "门禁：接口定稿", "#projects/alpha", "project:alpha"],
  ]);
  assert.match(fixture.composed[0].quote!.summary!, /验收 1\/2.*门禁待拍板/);
  assert.match(fixture.composed[1].quote!.summary!, /是否需要补证据？ 再检查构建/);
  for (const { quote, text } of fixture.composed) {
    assert.ok(quote!.summary!.length < 300 && !/[\n\u0007]/.test(quote!.summary!));
    assert.doesNotMatch(quote!.summary!, /\/tmp\/repo/);
    assert.match(text!, /^帮我梳理/);
  }
  fixture.bridge.chat.compose = async () => { throw Error("inactive"); };
  await ui.click("问 Neko");
  assert.deepEqual(fixture.toasts, [["无法带回主聊草稿，请重试。", "warn"]]);
  assert.match(ui.host.querySelector('[role="alert"]')!.textContent!, /无法带回主聊草稿/);
});

test("project chat prefers scoped bridge storage and clears its draft after an explicit send", async t => {
  const { bridge, drafts, toasts } = bridgeFixture();
  drafts.set(draftKey, "桥接草稿");
  const ui = await mount(t, roomApi(room()), "#projects/alpha", undefined, bridge);
  assert.equal(ui.host.querySelector("textarea")!.value, "桥接草稿");
  assert.equal(localStorage.getItem(draftKey), null);
  await ui.type("textarea", "新的草稿");
  assert.equal(drafts.get(draftKey), "新的草稿");
  assert.equal(localStorage.getItem(draftKey), null);
  await ui.click("返回项目列表");
  await ui.click("alpha");
  assert.equal(ui.host.querySelector("textarea")!.value, "新的草稿");
  await ui.click("发送");
  assert.equal(drafts.has(draftKey), false);
  bridge.storage.set = async () => { throw Error("quota"); };
  await ui.type("textarea", "不应丢失或绕过配额");
  assert.equal(ui.host.querySelector("textarea")!.value, "不应丢失或绕过配额");
  assert.equal(localStorage.getItem(draftKey), null);
  assert.deepEqual(toasts, [["无法保存项目草稿，当前输入仍在。", "warn"]]);
  assert.match(ui.host.textContent!, /浏览器无法保存草稿/);
});

test("late bridge hydration does not overwrite current input; Ask Neko hides without the bridge", async t => {
  const pending = Promise.withResolvers<string | null>();
  const { bridge } = bridgeFixture();
  bridge.storage.get = () => pending.promise;
  const ui = await mount(t, roomApi(room()), "#projects/alpha", undefined, bridge);
  await ui.type("textarea", "刚输入的内容");
  await act(async () => pending.resolve("过时草稿"));
  assert.equal(ui.host.querySelector("textarea")!.value, "刚输入的内容");
  const legacy = await mount(t, roomApi(room()), "#projects/alpha");
  assert.equal(legacy.host.querySelectorAll(".pr-ask-neko").length, 0);
  await legacy.type("textarea", "兼容草稿");
  assert.equal(localStorage.getItem(draftKey), "兼容草稿");
});

test("overview resolves a Gate with the displayed revision and fetches archived cards only on expansion", async t => {
  const project = room();
  project.summary.lifecycle = "needs_you";
  project.state.active_gate = {
    id: "g", kind: "plan", title: "选方案", question: "怎么做？", status: "open", recommended_option_id: "a",
    options: [{ id: "a", label: "方案 A", summary: "说明" }], opened_at: "today", resolution_text: null, resolved_at: null,
  };
  const calls: string[] = [];
  let resolution;
  const ui = await mount(t, async (path, options) => {
    calls.push(path);
    if (path === "plugins/neko-plugin-dev-projects/api/projects/alpha/state") {
      resolution = JSON.parse(String(options?.body));
      project.summary.lifecycle = "active";
      project.state.active_gate = null;
      return json(project);
    }
    if (isDetail(path)) return json(project);
    return json({ items: [summary("idle", "idle"), project.summary, ...(path.endsWith("true") ? [summary("history", "archived")] : [])] });
  });
  assert.deepEqual(calls, ["plugins/neko-plugin-dev-projects/api/projects?include_archived=false", snapshotPath]);
  assert.match(ui.host.textContent, /Needs You.*批准方案 A.*推进中/s);
  assert.equal(ui.host.querySelector(".pr-gate .dc-card .recommended .dc-rec-badge")?.textContent, "推荐");
  assert.equal(ui.host.querySelector(".pr-gate .dc-option-desc")?.textContent, "说明");
  await ui.click("批准方案 A");
  assert.equal(resolution, undefined, "selecting an option must not resolve the Gate");
  await ui.click("确认选择：批准方案 A");
  assert.deepEqual(resolution, { expected_revision: 3, resolve_gate: { id: "g", status: "approved", option_id: "a" } });
  assert.doesNotMatch(ui.host.textContent, /history|批准方案/);
  await ui.click("已归档");
  assert.equal(calls.at(-1), "plugins/neko-plugin-dev-projects/api/projects?include_archived=true");
  assert.match(ui.host.textContent, /history/);
});

test("mounted chat renders before POST settles, retries same UUID, excludes slot and foreign deltas, reconciles on completion", async t => {
  const sends: { text: string; request_id: string }[] = [];
  const first = Promise.withResolvers<Response>();
  let messages: ProjectMessage[] = [];
  const ui = await mount(t, async (path, options) => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: [summary("alpha")] });
    if (isDetail(path)) return json(room());
    if (path === "plugins/neko-plugin-dev-projects/api/projects/alpha/messages") {
      const body = JSON.parse(String(options?.body));
      sends.push(body);
      if (sends.length === 1) return first.promise;
      messages = [{ ...base, ...body }];
      return json({ message: messages[0], deduplicated: true, ok: true, run_state: "running" });
    }
    return json({ project_id: "alpha", messages, run_state: "idle", next_cursor: null });
  });
  await ui.click("alpha");
  await ui.type("textarea", "开工");
  assert.equal(await readProjectDraft("alpha"), "开工");
  await ui.click("返回项目列表");
  await ui.click("alpha");
  assert.equal(ui.host.querySelector("textarea")!.value, "开工");
  await ui.click("发送");
  assert.equal(await readProjectDraft("alpha"), "");
  assert.match(ui.host.textContent, /开工发送中/);
  const bubble = ui.host.querySelector(".pr-message");
  await act(async () => { first.reject(Error("网络断开")); });
  await ui.click("重发");
  assert.equal(sends.length, 2);
  assert.deepEqual(sends[1], sends[0]);
  const { request_id } = sends[0];
  assert.match(request_id, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i);
  assert.equal(ui.host.querySelector(".pr-message"), bubble);
  await ui.publish({ ...delta, request_id, delta: "其他插件" }, "another-plugin");
  await ui.publish({ ...delta, request_id, project_id: "other", delta: "跨项目" });
  await ui.publish({ ...delta, slot_id: "worker", request_id, message_id: 99, delta: "成员" });
  await ui.publish({ ...delta, slot_id: "worker", request_id, message_id: 2, delta: "同名串流" });
  assert.equal(ui.host.querySelectorAll(".pr-message").length, 1);
  await ui.publish({ ...delta, request_id });
  await ui.publish({ ...delta, request_id });
  assert.equal(ui.host.querySelectorAll(".pr-message").length, 2);
  assert.equal(ui.host.querySelector(".pr-message[data-role=assistant] .pr-bubble div")?.textContent, "开始");
  assert.ok(ui.host.querySelector(".pr-cursor"));
  assert.ok(ui.host.querySelector(".cat-thinking"));
  await ui.publish({ ...delta, request_id, seq: 2, delta: "\n```decision\n{未完成的选项" });
  assert.doesNotMatch(ui.host.textContent, /decision|未完成的选项/);
  assert.equal(ui.host.querySelector('[aria-label="引用助手回复"]'), null);
  messages.push({ ...base, id: 2, request_id, role: "assistant", text: "已完成", status: "done" });
  await ui.publish({ type: "project_turn_done", project_id: "alpha", slot_id: null, request_id, message_id: 2, status: "done" });
  assert.match(ui.host.textContent, /已完成/);
  assert.doesNotMatch(ui.host.textContent, /成员|跨项目|开始/);
  assert.equal(ui.host.querySelector(".pr-cursor"), null);
  assert.equal(ui.host.querySelector(".cat-thinking"), null);
});

function slotView(overrides: Partial<SlotView>): SlotView {
  return {
    slot_id: "ui", handle: "ui", activity: "quiescent", stage: "quiescent", workspace: "worktree" as const,
    continuity: "stateful" as const, read_only: false, goal: "改 UI", touches: ["src/**"], forbid: ["docs/**"],
    branch: "slot/ui", worktree_path: "/tmp/ui", criteria_ids: ["c1"], thread_id: null, provider: "codex",
    model: "default", sidebar_hidden: true, receipt_status: "done", receipt_summary: "完成", dirty_count: 0,
    changed_files: [], outside_touches: [], forbid_violations: [], updated_at: "today", ...overrides,
  };
}

test("Squad previews only the requested file, prevents unsafe merges and retains steer UUID across failures", async t => {
  const project = room();
  const file = "src/a + b.ts";
  const member = slotView({
    dirty_count: 1,
    changed_files: [{ path: file, status: "M", additions: 1, deletions: 1 }],
    outside_touches: ["docs/a"], forbid_violations: ["docs/a"],
  });
  project.slots.push(member);
  const diffPaths: string[] = [], steers: { request_id: string; text: string; mode: string }[] = [];
  const reads: string[] = [];
  let integration;
  const ui = await mount(t, async (path, options) => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: [project.summary] });
    if (isDetail(path)) {
      reads.push(path);
      return json(project);
    }
    if (path.includes("/messages?")) return json({ project_id: "alpha", messages: [], run_state: "idle", next_cursor: null });
    if (path.endsWith("/steer")) {
      steers.push(JSON.parse(String(options?.body)));
      if (steers.length === 1) throw Error("连接断开");
      return json({ ok: true, slot: member, message: base, deduplicated: true });
    }
    if (path.endsWith("/integrate")) {
      integration = JSON.parse(String(options?.body));
      member.stage = "integrated";
      return json({ integrated_commit: "abc", changed_files: [file], project });
    }
    diffPaths.push(path);
    return json({ slot_id: "ui", path: file, diff: "+ <img src=x>", truncated: true });
  });
  await ui.click("alpha");
  await ui.click("@ui");
  assert.ok(ui.host.querySelector("dialog[open]"));
  assert.match(ui.host.textContent, /越界改动.*触碰禁区/s);
  const mergeButton = () => [...ui.host.querySelectorAll("button")].find(b => b.textContent.includes("合流至"));
  assert.equal(mergeButton()?.disabled, true);
  assert.deepEqual(diffPaths, []);
  await ui.click(file);
  assert.deepEqual(diffPaths, ["plugins/neko-plugin-dev-projects/api/projects/alpha/slots/ui/diff?path=src%2Fa+%2B+b.ts"]);
  assert.equal(ui.host.querySelector("pre")?.textContent, "+ <img src=x>");
  assert.equal(ui.host.querySelector("img"), null);
  assert.match(ui.host.textContent, /仅展示截取部分/);
  await ui.type("dialog textarea", "撤回越界修改");
  await ui.click("发送纠偏");
  await ui.click("重发纠偏");
  assert.equal(steers.length, 2);
  assert.deepEqual(steers[0], steers[1]);
  assert.equal(steers[0].mode, "steer");
  assert.equal(steers[0].text, "撤回越界修改");
  member.dirty_count = 0;
  member.outside_touches = [];
  member.forbid_violations = [];
  reads.length = 0;
  await ui.click("刷新");
  assert.deepEqual(reads, [scanPath]);
  assert.equal(mergeButton()?.disabled, false);
  await ui.click("合流至");
  assert.deepEqual(integration, { expected_revision: 3 });
  assert.equal(mergeButton(), undefined);
});

test("create form posts trimmed criteria and opens the new room; older pages prepend once", async t => {
  let created;
  const ui = await mount(t, async (path, options) => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: [] });
    if (path === "plugins/neko-plugin-dev-projects/api/projects") {
      created = JSON.parse(String(options?.body));
      return json(room());
    }
    if (isDetail(path)) return json(room());
    const older = path.includes("cursor=prev");
    return json({ project_id: "alpha", run_state: "idle", next_cursor: older ? null : "prev",
      messages: older ? [{ ...base, id: 0, request_id: "first", text: "之前" }, base] : [base] });
  });
  await ui.click("新建项目");
  await ui.type("input[name=title]", " 名称 ");
  await ui.type("input[name=repo_path]", "/repo");
  await ui.type("textarea[name=criteria]", " A\n\nB ");
  await ui.click("创建并进入战情室");
  assert.deepEqual(created, {
    title: "名称", repo_path: "/repo", intent: "", criteria: [{ id: "c1", text: "A" }, { id: "c2", text: "B" }],
  });
  await ui.click("查看更早的消息");
  assert.deepEqual([...ui.host.querySelectorAll(".pr-bubble")].map(el => el.textContent), ["之前", "开工"]);
  assert.doesNotMatch(ui.host.textContent, /查看更早/);
});

test("room renders before Git finishes and a same-revision update keeps the Gate editable", async t => {
  const project = room();
  project.state.active_gate = {
    id: "g", status: "open", options: [], question: "是否继续？", kind: "plan", title: "计划",
    recommended_option_id: null, resolution_text: null, opened_at: "today", resolved_at: null,
  };
  const scan = Promise.withResolvers<Response>();
  const original = json(project);
  const reads: string[] = [];
  const ui = await mount(t, async path => {
    if (path.includes("/messages?")) return json({ messages: [], run_state: "idle", next_cursor: null });
    reads.push(path);
    return path === scanPath ? scan.promise : json(project);
  }, "#projects/alpha");
  assert.deepEqual(reads, [snapshotPath, scanPath]);
  assert.ok(ui.host.querySelector(".dc-option:not(:disabled)"));
  await ui.type(".pr-gate textarea", "保留意见");
  project.summary.updated_at = "tomorrow";
  project.summary.title = "新标题";
  await ui.publish({ type: "project_updated", project_id: "alpha", slot_id: null, revision: 3, lifecycle: "needs_you" });
  assert.ok(ui.host.querySelector(".dc-option:not(:disabled)"));
  await act(async () => { scan.resolve(original); });
  assert.equal(ui.host.querySelector(".pr-room-head h2")!.textContent, "新标题");
  assert.equal(ui.host.querySelector(".pr-gate textarea")!.value, "保留意见");
  assert.deepEqual(reads, [snapshotPath, scanPath, snapshotPath]);
});

test("a stale gate uses the 409 snapshot and requires a fresh user decision", async t => {
  const project = room();
  project.state.active_gate = {
    id: "g1", status: "open", options: [], question: "是否继续？", kind: "plan", title: "第一版",
    recommended_option_id: null, resolution_text: null, opened_at: "today", resolved_at: null,
  };
  const writes: number[] = [];
  const ui = await mount(t, async (path, options) => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: [project.summary] });
    if (isDetail(path)) return json(project);
    if (path.endsWith("/state")) {
      writes.push(JSON.parse(String(options?.body)).expected_revision);
      if (writes.length === 1) {
        project.state.revision = project.summary.revision = 4;
        project.state.active_gate!.title = "第二版";
        return Response.json({ detail: { current: project, message: "版本冲突" } }, { status: 409 });
      }
      project.state.active_gate = null;
      return json(project);
    }
    return json({ project_id: "alpha", messages: [], run_state: "idle", next_cursor: null });
  });
  await ui.click("alpha");
  await ui.type(".pr-gate textarea", "只适用第一版");
  await ui.click("批准");
  assert.deepEqual(writes, []);
  await ui.click("确认选择：批准");
  assert.match(ui.host.textContent, /第二版.*版本冲突/s);
  assert.equal(ui.host.querySelector("textarea[aria-label=补充说明]")!.value, "");
  assert.deepEqual(writes, [3]);
  assert.equal(ui.host.querySelector(".dc-inline-confirm"), null);
  await ui.click("批准");
  assert.deepEqual(writes, [3]);
  await ui.click("确认选择：批准");
  assert.deepEqual(writes, [3, 4]);
  assert.doesNotMatch(ui.host.textContent, /版本冲突|批准/);
});

test("early SSE chunks wait for the anchor feed and survive a running snapshot without duplication", async t => {
  const firstPage = Promise.withResolvers<Response>();
  const ui = await mount(t, async path => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: [summary("alpha")] });
    if (isDetail(path)) return json(room());
    return firstPage.promise;
  });
  await ui.click("alpha");
  const tool = { id: "a", kind: "tool", name: "exec", title: "命令", summary: "执行测试", ok: null, pending: true };
  await ui.publish({ ...delta, activities: [tool] });
  await ui.publish(delta);
  await ui.publish({ ...delta, seq: 2, delta: "执行" });
  assert.doesNotMatch(ui.host.textContent, /开始/);
  await act(async () => {
    firstPage.resolve(json({ project_id: "alpha", run_state: "running", next_cursor: null, messages: [
      base, { ...base, role: "assistant", id: 2, text: "开始", status: "running" },
    ] }));
  });
  assert.match(ui.host.textContent, /开工.*开始执行/s);
  assert.equal(ui.host.querySelectorAll(".pr-message").length, 2);
  await ui.publish({ ...delta, seq: 2, delta: "执行" });
  assert.ok(ui.host.querySelector(".tool-trace.pending"));
  await ui.publish({ ...delta, seq: 3, delta: "", activities: [{ ...tool, ok: true, pending: false }] });
  assert.ok(ui.host.querySelector(".tool-trace.ok"));
  assert.equal(ui.host.textContent.match(/开始执行/g)?.length, 1);
});

test("archive and restore use the current integer revision even when shell api flattens a conflict", async t => {
  let item = summary("alpha");
  const writes: unknown[] = [];
  const ui = await mount(t, async (path, options) => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) {
      return json({ items: item.lifecycle === "archived" && path.endsWith("false") ? [] : [item] });
    }
    const body = JSON.parse(String(options?.body));
    writes.push(body);
    if (writes.length === 1) {
      item.revision++;
      throw Error("请求失败，请检查服务并重试");
    }
    item = { ...summary("alpha", body.archive ? "archived" : "active"), revision: item.revision + 1 };
    return json({ ...room(), summary: item });
  });
  await ui.click("归档");
  assert.equal(writes.length, 1);
  assert.match(ui.host.textContent, /请求失败/);
  await ui.click("归档");
  assert.doesNotMatch(ui.host.textContent, /alpha/);
  await ui.click("已归档");
  await ui.click("恢复");
  assert.deepEqual(writes, [
    { expected_revision: 3, archive: true }, { expected_revision: 4, archive: true }, { expected_revision: 5, archive: false },
  ]);
  assert.match(ui.host.textContent, /推进中.*alpha/s);
});

test("anchor history does not wait for worktree detail; archived rooms remain read-only", async t => {
  const detail = Promise.withResolvers<Response>();
  const ui = await mount(t, async path => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: path.endsWith("true") ? [summary("alpha", "archived")] : [] });
    if (path === snapshotPath) return detail.promise;
    if (path === scanPath) return json({ ...room(), summary: summary("alpha", "archived") });
    return json({ project_id: "alpha", run_state: "archived", next_cursor: null, messages: [base] });
  });
  await ui.click("已归档");
  await ui.click("alpha");
  assert.match(ui.host.textContent, /开工/);
  assert.ok(ui.host.querySelector("textarea")!.disabled);
  await act(async () => { detail.resolve(json({ ...room(), summary: summary("alpha", "archived") })); });
  assert.ok(ui.host.querySelector("textarea")!.disabled);
  assert.match(ui.host.querySelector("textarea")!.placeholder, /归档/);
});

test("sync replaces disconnected history and uses the new cursor without retaining orphan deltas", async t => {
  const rows = (start: number, end: number) => Array.from({ length: end - start + 1 }, (_, i) => ({
    ...base, id: start + i, request_id: "r" + (start + i), text: "m" + (start + i), status: "done",
  }));
  let reconnected = false;
  const cursors: string[] = [];
  const ui = await mount(t, async path => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: [summary("alpha")] });
    if (isDetail(path)) return json(room());
    const cursor = new URL(path, "http://localhost").searchParams.get("cursor");
    if (cursor) cursors.push(cursor);
    const messages = !reconnected ? rows(1, 12) : cursor === "17" ? rows(5, 16) :
      cursor === "5" ? rows(1, 4) : rows(17, 28);
    return json({ project_id: "alpha", run_state: "idle", messages,
      next_cursor: !reconnected || cursor === "5" ? null : cursor === "17" ? "5" : "17" });
  });
  await ui.click("alpha");
  const displayed = () => [...ui.host.querySelectorAll(".pr-bubble")].map(el => el.textContent);
  assert.deepEqual(displayed(), rows(1, 12).map(m => m.text));
  await ui.publish({ ...delta, request_id: "r24", message_id: 200, delta: "遗留片段" });
  await ui.publish({ ...delta, slot_id: "worker", request_id: "r24", message_id: 201, delta: "成员" });
  reconnected = true;
  await ui.publish({ type: "sync" });
  assert.deepEqual(displayed(), rows(17, 28).map(m => m.text));
  await ui.click("查看更早的消息");
  await ui.publish({ type: "sync" });
  await ui.click("查看更早的消息");
  assert.deepEqual(cursors, ["17", "5"]);
  assert.deepEqual(displayed(), rows(1, 28).map(m => m.text));
});

test("reconnecting an initially empty chat adopts the first history cursor", async t => {
  let reconnected = false;
  const ui = await mount(t, async path => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: [summary("alpha")] });
    if (isDetail(path)) return json(room());
    const older = path.includes("cursor=17");
    const messages = reconnected ? [older ? base : { ...base, id: 17, request_id: "new", text: "新消息" }] : [];
    return json({ run_state: "idle", messages, next_cursor: reconnected && !older ? "17" : null });
  });
  await ui.click("alpha");
  reconnected = true;
  await ui.publish({ type: "sync" });
  await ui.click("查看更早的消息");
  assert.deepEqual([...ui.host.querySelectorAll(".pr-bubble")].map(el => el.textContent), ["开工", "新消息"]);
});

function candidate(squad_id: string, live_in_codex = true, already_imported = false): CodexImportCandidate {
  return {
    squad_id, title: "小队 " + squad_id, repo_name: "workspace", repo_path: "/work/workspace",
    revision: 3, slot_count: 2, anchor_thread_id: "thread-" + squad_id, updated_at: "today",
    live_in_codex, already_imported,
  };
}

test("both inbox entry points discover on demand and default to all live, unimported Codex squads", async t => {
  const calls: string[] = [];
  const payloads: CodexImportPayload[] = [];
  const items = [candidate("one"), candidate("old", false), candidate("synced", true, true), candidate("two")];
  const projects = [summary("one"), summary("two")];
  const ui = await mount(t, async (path, options) => {
    calls.push((options?.method ?? "GET") + " " + path);
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: payloads.length ? projects : [] });
    if (path.endsWith("/codex-candidates")) return json({ source_dir: "/private/squads", items });
    payloads.push(JSON.parse(String(options?.body)));
    return json({ imported_count: 2, updated_count: 0, project_ids: ["one", "two"], items: projects });
  });
  assert.deepEqual(calls, ["GET plugins/neko-plugin-dev-projects/api/projects?include_archived=false"]);
  const buttons = [...ui.host.querySelectorAll("button")].filter(b => b.textContent === "导入 Codex 小队");
  assert.equal(buttons.length, 2);
  await act(async () => { buttons[1].click(); });
  const dialog = ui.host.querySelector("dialog[open]")!;
  assert.match(dialog.textContent, /小队 one.*workspace · 2 个槽位.*活跃.*小队 two/s);
  assert.doesNotMatch(dialog.textContent, /小队 old|小队 synced|\/private|\/work/);
  assert.equal(dialog.querySelectorAll('input[type="checkbox"]:checked').length, 2);
  await ui.click("确认导入");
  assert.deepEqual(payloads, [{ squad_ids: ["one", "two"], only_live: true, include_archived_as_archived: false }]);
  assert.deepEqual(calls.slice(1), [
    "GET plugins/neko-plugin-dev-projects/api/projects/codex-candidates", "POST plugins/neko-plugin-dev-projects/api/projects/codex-import", "GET plugins/neko-plugin-dev-projects/api/projects?include_archived=false",
  ]);
  assert.equal(ui.host.querySelector("dialog"), null);
  assert.match(ui.host.textContent, /已导入 2 个小队.*推进中.*one.*two/s);
});

test("sync is opt-in and hidden history is excluded even after selecting all", async t => {
  const items = [candidate("sync", true, true), candidate("history", false), candidate("both", false, true)];
  const writes: CodexImportPayload[] = [];
  const ui = await mount(t, async (path, options) => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: [summary("sync")] });
    if (path.endsWith("/codex-candidates")) return json({ source_dir: "/squads", items });
    writes.push(JSON.parse(String(options?.body)));
    return json({ imported_count: 0, updated_count: 1, project_ids: ["sync"], items: [summary("sync")] });
  });
  await ui.click("导入 Codex 小队");
  assert.match(ui.host.textContent, /没有符合当前筛选条件/);
  await ui.click("确认导入");
  assert.equal(writes.length, 0);
  await ui.click("显示已导入");
  assert.equal(ui.host.querySelectorAll("dialog input").length, 1);
  assert.equal(ui.host.querySelector("dialog input")!.checked, false);
  await ui.click("显示非活跃");
  assert.equal(ui.host.querySelectorAll("dialog input").length, 3);
  await ui.click("全选");
  await ui.click("显示非活跃");
  await ui.click("确认同步");
  assert.deepEqual(writes, [{ squad_ids: ["sync"], only_live: true, include_archived_as_archived: false }]);
  assert.match(ui.host.textContent, /已同步 1 个/);
});

test("history is archived only on explicit selection; failure preserves the selection and retry blocks double submit", async t => {
  const writes: CodexImportPayload[] = [];
  const pending = Promise.withResolvers<Response>();
  let attempts = 0;
  const ui = await mount(t, async (path, options) => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: [] });
    if (path.endsWith("/codex-candidates")) {
      if (!attempts++) throw Error("扫描中断");
      return json({ source_dir: "/squads", items: [candidate("live"), candidate("old", false)] });
    }
    writes.push(JSON.parse(String(options?.body)));
    if (writes.length === 1) return Response.json({ detail: "导入中断" }, { status: 503 });
    return pending.promise;
  });
  await ui.click("导入 Codex 小队");
  assert.match(ui.host.textContent, /扫描中断/);
  await ui.click("刷新");
  await ui.click("显示非活跃");
  const boxes = ui.host.querySelectorAll("dialog input");
  assert.equal(boxes[0].checked, true);
  assert.equal(boxes[1].checked, false);
  await act(async () => { boxes[0].click(); boxes[1].click(); });
  await ui.click("确认导入");
  assert.match(ui.host.textContent, /导入中断/);
  await ui.click("确认导入");
  await ui.click("处理中");
  const expected = { squad_ids: ["old"], only_live: false, include_archived_as_archived: true };
  assert.deepEqual(writes, [expected, expected]);
  await act(async () => {
    pending.resolve(json({ imported_count: 1, updated_count: 0, project_ids: ["old"], items: [summary("old", "archived")] }));
  });
  assert.equal(ui.host.querySelector("dialog"), null);
});

test("umbrella workspace hides blank branches and labels each member with its own repo and merge target", async t => {
  const project = room();
  project.summary = { ...project.summary, repo_path: "/work/workspace", repo_name: "workspace", default_branch: "", integration_branch: null };
  project.slots = [
    slotView({ repo_path: "/work/workspace/web/", integration_branch: "integration/web" }),
    slotView({ slot_id: "api", handle: "api", repo_path: "/work/workspace/backend", integration_branch: "integration/api" }),
    slotView({ slot_id: "root", handle: "root", repo_path: "/work/workspace/", integration_branch: null }),
    slotView({ slot_id: "none", handle: "none", repo_path: null }),
  ];
  const ui = await mount(t, async path => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: [project.summary] });
    if (isDetail(path)) return json(project);
    return json({ project_id: "alpha", messages: [], run_state: "idle", next_cursor: null });
  });
  assert.equal(ui.host.querySelector(".pr-project-link small")?.textContent, "workspace");
  await ui.click("alpha");
  assert.deepEqual([...ui.host.querySelectorAll(".pr-strip .pr-repo")].map(el => el.textContent), ["web", "backend"]);
  await ui.click("小队");
  const dialog = ui.host.querySelector("dialog")!;
  assert.match(dialog.textContent, /workspace · v3/);
  assert.doesNotMatch(dialog.textContent, /→|\/work| ·  · /);
  const tabs = dialog.querySelectorAll(".pr-tabs button");
  await act(async () => { tabs[1].click(); });
  assert.equal(dialog.querySelector("h3 .pr-repo")?.textContent, "web");
  assert.match(dialog.textContent, /合流至 integration\/web/);
  await act(async () => { tabs[2].click(); });
  assert.equal(dialog.querySelector("h3 .pr-repo")?.textContent, "backend");
  assert.match(dialog.textContent, /合流至 integration\/api/);
  await act(async () => { tabs[3].click(); });
  assert.equal(dialog.querySelector("h3 .pr-repo"), null);
  assert.doesNotMatch(dialog.textContent, /合流至/);
});

test("a partial batch refreshes the list on failure and reports IDs missing from the retry result", async t => {
  let writes = 0;
  const ui = await mount(t, async path => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: writes ? [summary("first")] : [] });
    if (path.endsWith("/codex-candidates")) return json({ source_dir: "/squads", items: [candidate("first"), candidate("second")] });
    if (++writes === 1) throw Error("第二个小队版本冲突");
    return json({ imported_count: 0, updated_count: 1, project_ids: ["first"], items: [summary("first")] });
  });
  await ui.click("导入 Codex 小队");
  await ui.click("确认导入");
  assert.equal(ui.host.querySelector(".pr-project-link strong")?.textContent, "first");
  assert.match(ui.host.querySelector("dialog")!.textContent, /第二个小队版本冲突/);
  assert.equal(writes, 1);
  await ui.click("确认导入");
  assert.match(ui.host.textContent, /已同步 1 个.*1 个小队未处理/);
});

test("Needs You cards archive directly and show only the first four pulses plus the remainder", async t => {
  const item = summary("attention", "needs_you");
  item.slot_pulse = Array.from({ length: 7 }, (_, i) => ({
    slot_id: String(i), handle: "member" + i, stage: "running", activity: "running",
  }));
  const active = { ...summary("other"), slot_pulse: item.slot_pulse.slice(0, 4) };
  const calls: unknown[] = [];
  const ui = await mount(t, async (path, options) => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: calls.length ? [active] : [item, active] });
    if (path === "plugins/neko-plugin-dev-projects/api/projects/attention") return json({ ...room(), summary: item });
    calls.push([path, options?.method, JSON.parse(String(options?.body))]);
    return json({ ...room(), summary: summary(item.id, "archived") });
  });
  const card = ui.host.querySelector('[data-lifecycle="needs_you"]')!;
  assert.equal(card.querySelectorAll(".pr-pulse").length, 4);
  assert.match(card.textContent, /@member0.*@member1.*@member2.*@member3/s);
  assert.doesNotMatch(card.textContent, /@member4/);
  assert.equal(card.querySelector(".pr-more")?.textContent, "+3");
  assert.equal(ui.host.querySelectorAll(".pr-more").length, 1);
  await ui.click("归档");
  assert.deepEqual(calls, [["plugins/neko-plugin-dev-projects/api/projects/attention/state", "PATCH", { expected_revision: 3, archive: true }]]);
  assert.equal(ui.host.querySelector('[data-lifecycle="needs_you"]'), null);
});

test("single remove requires inline confirmation, supports cancel, and re-confirms after a 409", async t => {
  const requests: unknown[] = [];
  const item = summary("old #1", "archived");
  const ui = await mount(t, async (path, options) => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: path.endsWith("true") && requests.length < 2 ? [item] : [] });
    requests.push([path, options?.method, options?.body]);
    if (requests.length === 1) return Response.json({ detail: "项目正在运行" }, { status: 409 });
    return json({ ok: true, deleted_id: item.id });
  });
  await ui.click("已归档");
  await ui.click("移除");
  assert.match(ui.host.querySelector(".pr-confirm")!.textContent, /old #1.*不影响源仓库与 Codex 工作树/s);
  await ui.click("取消");
  assert.equal(ui.host.querySelector(".pr-confirm"), null);
  assert.equal(requests.length, 0);
  await ui.click("移除");
  await ui.click("确认移除");
  assert.match(ui.host.textContent, /项目正在运行/);
  assert.equal(ui.host.querySelector(".pr-confirm"), null);
  await ui.click("移除");
  assert.equal(requests.length, 1);
  await ui.click("确认移除");
  assert.deepEqual(requests, Array(2).fill(["plugins/neko-plugin-dev-projects/api/projects/old%20%231", "DELETE", undefined]));
  assert.equal(ui.host.querySelector(".pr-card"), null);
});

test("organize selects only idle or fully verified unarchived projects and archives each using its own revision", async t => {
  const items = [
    { ...summary("idle", "idle"), revision: 5 },
    { ...summary("done"), revision: 7, criteria_progress: { verified: 2, total: 2 } },
    { ...summary("gate", "needs_you"), criteria_progress: { verified: 1, total: 1 } },
    { ...summary("zero"), criteria_progress: { verified: 0, total: 0 } },
    summary("partial"),
    { ...summary("old", "archived"), criteria_progress: { verified: 2, total: 2 } },
  ];
  const writes: unknown[] = [];
  const ui = await mount(t, async (path, options) => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: items.filter(i => path.endsWith("true") || !i.archived_at) });
    if (path === "plugins/neko-plugin-dev-projects/api/projects/gate") return json({ ...room(), summary: items[2] });
    const item = items.find(i => path === "plugins/neko-plugin-dev-projects/api/projects/" + i.id + "/state")!;
    writes.push([item.id, options?.method, JSON.parse(String(options?.body))]);
    item.lifecycle = "archived";
    item.archived_at = "today";
    return json({ ...room(), summary: item });
  });
  await ui.click("已归档");
  await ui.click("整理");
  await ui.click("全选");
  assert.equal(ui.host.querySelectorAll(".pr-card input:checked").length, 6);
  await ui.click("取消全选");
  assert.equal(ui.host.querySelectorAll(".pr-card input:checked").length, 0);
  await ui.click("全选已完结");
  const checked = [...ui.host.querySelectorAll(".pr-card input:checked")].map(el => el.getAttribute("aria-label"));
  assert.deepEqual(checked, ["选择 gate", "选择 idle", "选择 done"]);
  assert.match(ui.host.textContent, /已选 3 个/);
  await act(async () => { ui.host.querySelector('input[aria-label="选择 old"]')!.click(); });
  assert.match(ui.host.textContent, /已选 4 个.*跳过已归档/s);
  await ui.click("批量归档");
  assert.deepEqual(writes, [
    ["gate", "PATCH", { expected_revision: 3, archive: true }],
    ["idle", "PATCH", { expected_revision: 5, archive: true }],
    ["done", "PATCH", { expected_revision: 7, archive: true }],
  ]);
  assert.match(ui.host.textContent, /已选 0 个.*已归档 3 个项目/s);
  await ui.click("完成整理");
  assert.equal(ui.host.querySelector(".pr-card input"), null);
});

test("batch removal invalidates confirmation when selection changes and retains only rejected rows", async t => {
  let items = [summary("running"), summary("ready", "idle"), summary("old", "archived")];
  const calls: string[] = [];
  const ui = await mount(t, async (path, options) => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: items.filter(i => path.endsWith("true") || !i.archived_at) });
    calls.push(options?.method + " " + path);
    const id = path.split("/").at(-1);
    if (id === "running") return Response.json({ detail: "成员仍在运行" }, { status: 409 });
    items = items.filter(i => i.id !== id);
    return json({ ok: true, deleted_id: id });
  });
  await ui.click("整理");
  await ui.click("已归档");
  await ui.click("全选");
  await ui.click("批量移除");
  assert.match(ui.host.querySelector(".pr-confirm")!.textContent, /3 个项目.*仅从 Neko.*不影响源仓库与 Codex 工作树/s);
  await ui.click("取消");
  assert.match(ui.host.textContent, /已选 3 个/);
  await ui.click("批量移除");
  await act(async () => { ui.host.querySelector('input[aria-label="选择 ready"]')!.click(); });
  assert.ok(!ui.host.querySelector(".pr-confirm"));
  await ui.click("批量移除");
  await ui.click("已归档");
  assert.ok(!ui.host.querySelector(".pr-confirm"));
  assert.match(ui.host.textContent, /已选 1 个/);
  await ui.click("全选");
  await ui.click("批量移除");
  assert.match(ui.host.querySelector(".pr-confirm")!.textContent, /2 个项目/);
  assert.deepEqual(calls, []);
  await ui.click("确认移除");
  assert.deepEqual(calls, ["DELETE plugins/neko-plugin-dev-projects/api/projects/running", "DELETE plugins/neko-plugin-dev-projects/api/projects/ready"]);
  assert.match(ui.host.textContent, /已选 1 个.*已移除 1 个项目.*1 个失败.*成员仍在运行/s);
  assert.equal(ui.host.querySelector(".pr-card input:checked")?.getAttribute("aria-label"), "选择 running");
  await ui.click("已归档");
  assert.equal(ui.host.querySelector('input[aria-label="选择 old"]')!.checked, false);
});

test("an SSE revision change invalidates pending removal before deleting a mixed selection", async t => {
  let items = [summary("idle", "idle"), summary("old", "archived")];
  const writes: string[] = [];
  const ui = await mount(t, async (path, options) => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: items.filter(i => path.endsWith("true") || !i.archived_at) });
    writes.push(options?.method + " " + path);
    const id = path.split("/").at(-1);
    items = items.filter(i => i.id !== id);
    return json({ ok: true, deleted_id: id });
  });
  await ui.click("整理");
  await ui.click("已归档");
  await ui.click("全选");
  await ui.click("批量移除");
  assert.deepEqual([...ui.host.querySelectorAll(".pr-confirm li")].map(el => el.textContent), ["idle · repo", "old · repo"]);
  items[0].revision++;
  await ui.publish({ type: "project_updated", project_id: "idle", slot_id: null, lifecycle: "idle", revision: 4 });
  assert.ok(!ui.host.querySelector(".pr-confirm"));
  assert.equal(writes.length, 0);
  await ui.click("批量移除");
  await ui.click("确认移除");
  assert.deepEqual(writes, ["DELETE plugins/neko-plugin-dev-projects/api/projects/idle", "DELETE plugins/neko-plugin-dev-projects/api/projects/old"]);
  assert.equal(ui.host.querySelectorAll(".pr-card").length, 0);
  assert.match(ui.host.textContent, /已选 0 个.*已移除 2 个项目/s);
});

test("project links round-trip encoded IDs and reject malformed or nested path segments", () => {
  const hash = projectHash("A + 项目", "ui?x&y+1");
  assert.equal(hash, "#projects/A%20%2B%20%E9%A1%B9%E7%9B%AE?slot=ui%3Fx%26y%2B1");
  assert.deepEqual(parseProjectHash(hash), { projectId: "A + 项目", slotId: "ui?x&y+1" });
  assert.equal(projectHash(), "#projects");
  assert.deepEqual(parseProjectHash("#projects/p?slot="), { projectId: "p" });
  assert.deepEqual(parseProjectHash("#projects/p?slot=.."), { projectId: "p" });
  for (const invalid of ["#projects?slot=ui", "#projects/", "#projects/%", "#projects/%2E%2E",
    "#projects/root/child", "#projects/other%2Fid", "#projects/%00", "#plugins/p"]) {
    assert.deepEqual(parseProjectHash(invalid), {});
  }
});

async function traverse(delta: number) {
  await act(async () => {
    window.history.go(delta);
    await window.happyDOM.whenAsyncComplete();
  });
}

function team(id: string) {
  const project = room(id);
  project.slots = [
    slotView({ slot_id: "ui", handle: "ui", goal: "完善页面" }),
    slotView({ slot_id: "core", handle: "core", goal: "同步会话" }),
  ];
  return project;
}

test("cold slot link waits for detail and changing tabs, closing and returning to inbox write clean hashes", async t => {
  const paths: string[] = [];
  const detail = Promise.withResolvers<Response>();
  const ui = await mount(t, async path => {
    paths.push(path);
    if (path === snapshotPath) return detail.promise;
    if (path === scanPath) return json(team("alpha"));
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: [summary("alpha")] });
    return json({ project_id: "alpha", run_state: "idle", next_cursor: null, messages: [] });
  }, "#projects/alpha?slot=core");
  assert.deepEqual(paths.slice().sort(), ["plugins/neko-plugin-dev-projects/api/projects/alpha/messages?limit=12", snapshotPath]);
  assert.ok(!ui.host.querySelector("dialog"));
  await act(async () => { detail.resolve(json(team("alpha"))); });
  const sheet = ui.host.querySelector("dialog[open]")!;
  assert.match(sheet.textContent, /同步会话/);
  const tabs = sheet.querySelectorAll(".pr-tabs button");
  await act(async () => { tabs[1].click(); });
  assert.equal(window.location.hash, "#projects/alpha?slot=ui");
  assert.match(sheet.textContent, /完善页面/);
  await ui.click("项目契约");
  assert.equal(window.location.hash, "#projects/alpha");
  assert.match(sheet.textContent, /保持接口/);
  await act(async () => { tabs[2].click(); });
  assert.equal(window.location.hash, "#projects/alpha?slot=core");
  await ui.click("关闭抽屉");
  assert.equal(window.location.hash, "#projects/alpha");
  assert.ok(!ui.host.querySelector("dialog"));
  assert.equal(paths.length, 3);
  assert.equal(paths.at(-1), scanPath);
  await ui.click("返回项目列表");
  assert.equal(window.location.hash, "#projects");
  assert.ok(ui.host.querySelector(".pr-inbox"));
  await ui.click("alpha");
  assert.equal(window.location.hash, "#projects/alpha");
  assert.ok(!ui.host.querySelector("dialog"));
});

test("back, forward and hash edits follow member and room changes without remounting the same chat", async t => {
  const ui = await mount(t, async path => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: [summary("alpha")] });
    const id = path.split("?")[0].split("/")[4];
    return path.includes("/messages?") ? json({ project_id: id, run_state: "idle", next_cursor: null, messages: [] }) : json(team(id));
  }, "#projects?from=desktop");
  await ui.click("alpha");
  await ui.type("textarea", "草稿");
  const composer = ui.host.querySelector("textarea")!;
  await ui.click("@ui");
  assert.equal(window.location.hash, "#projects/alpha?slot=ui");
  await act(async () => { ui.host.querySelectorAll("dialog .pr-tabs button")[2].click(); });
  assert.equal(window.location.hash, "#projects/alpha?slot=core");
  await traverse(-1);
  assert.match(ui.host.querySelector("dialog")!.textContent, /完善页面/);
  await traverse(-1);
  assert.equal(window.location.hash, "#projects/alpha");
  assert.ok(!ui.host.querySelector("dialog"));
  assert.ok(composer === ui.host.querySelector("textarea"));
  assert.equal(composer.value, "草稿");
  await traverse(1);
  assert.match(ui.host.querySelector("dialog")!.textContent, /完善页面/);
  await act(async () => {
    window.location.hash = "#projects/beta?slot=core";
    await window.happyDOM.whenAsyncComplete();
  });
  assert.equal(ui.host.querySelector(".pr-room-head h2")?.textContent, "beta");
  assert.match(ui.host.querySelector("dialog")!.textContent, /同步会话/);
  assert.equal(ui.host.querySelector(".pr-compose textarea")!.value, "");
});

test("late create response cannot take over a project link opened while the request was pending", async t => {
  const created = Promise.withResolvers<Response>();
  const ui = await mount(t, async path => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: [] });
    if (path === "plugins/neko-plugin-dev-projects/api/projects") return created.promise;
    if (path.includes("/messages?")) return json({ messages: [], run_state: "idle", next_cursor: null });
    return json(team(path.split("?")[0].split("/")[4]));
  });
  await ui.click("新建项目");
  await ui.type("input[name=title]", "alpha");
  await ui.type("input[name=repo_path]", "/repo");
  await ui.click("创建并进入战情室");
  await act(async () => {
    window.location.hash = "#projects/beta?slot=core";
    await window.happyDOM.whenAsyncComplete();
  });
  await act(async () => { created.resolve(json(room("alpha"))); });
  assert.equal(window.location.hash, "#projects/beta?slot=core");
  assert.match(ui.host.querySelector("dialog")!.textContent, /同步会话/);
});

test("project Markdown shares code controls, tool trace and the shell's local artifact drawer", async t => {
  const code = Array.from({ length: 26 }, (_, i) => "const x" + i + " = 0;").join("\n");
  const reply: ProjectMessage = {
    ...base, role: "assistant", id: 2, status: "done",
    text: [
      "## 结果", "| 任务 | 状态 |\n| --- | --- |\n| 测试 | 通过 |", "~~~ts\n" + code + "\n~~~",
      "[查看报告](docs/report%20v2.md) [外部](https://example.org/page.md) [危险](javascript:alert(1))",
    ].join("\n\n"),
    activities: [
      { id: "a", kind: "tool", name: "exec", title: "命令", summary: "执行测试", ok: true, pending: false },
      { id: "b", kind: "tool", name: "upload", title: "未上传", summary: "", ok: false, pending: false },
    ],
  };
  const opened: string[] = [];
  const ui = await mount(t, async path => isDetail(path) ? json(room()) :
    json({ messages: [reply], run_state: "idle", next_cursor: null }), "#projects/alpha", async path => {
    opened.push(path);
    return { path, name: "report v2.md", content: "# 详细报告", size: 12, updated_at: "", truncated: false };
  });
  assert.equal(ui.host.querySelector(".md h2")?.textContent, "结果");
  assert.equal(ui.host.querySelector(".md-table td")?.textContent, "测试");
  assert.ok(ui.host.querySelector(".md-code-preview"));
  await ui.click("展开全部");
  assert.ok(!ui.host.querySelector(".md-code-preview"), "expanded code must drop its preview class");
  await ui.click("收起代码");
  assert.ok(ui.host.querySelector(".md-code-preview"));
  await ui.click("复制");
  assert.equal(window.getSelection()?.toString(), code);
  assert.match(ui.host.textContent, /剪贴板不可用/);
  assert.ok(ui.host.querySelector(".tool-trace.err"));
  const traceBar = ui.host.querySelector(".tool-trace-bar")!;
  assert.equal(traceBar.getAttribute("aria-expanded"), "false");
  await ui.click("未上传");
  assert.equal(traceBar.getAttribute("aria-expanded"), "true");
  assert.deepEqual([...ui.host.querySelectorAll(".tool-trace-row")].map(el => el.textContent), ["执行测试", "未上传"]);
  await ui.click("未上传");
  assert.equal(traceBar.getAttribute("aria-expanded"), "false");
  assert.ok(!ui.host.querySelector(".tool-trace-list") || ui.host.querySelector(".tool-trace .tide-fold[inert]"));
  assert.equal(ui.host.querySelectorAll("a").length, 2);
  assert.equal(ui.host.querySelector("a[target=_blank]")?.getAttribute("rel"), "noopener noreferrer");
  assert.deepEqual(opened, []);
  await act(async () => { ui.host.querySelector(".markdown-artifact-link")!.click(); });
  assert.deepEqual(opened, ["docs/report v2.md"]);
  assert.equal(ui.host.querySelector("dialog[open] .md h1")?.textContent, "详细报告");
  await ui.click("关闭 Markdown 预览");
  assert.equal(window.location.hash, "#projects/alpha");
});

test("reply selection, cancel, optimistic bubble and retry retain the quoted message and accept the server echo", async t => {
  const assistant = { ...base, role: "assistant", id: 2, status: "done", text: "执行方案" };
  const first = Promise.withResolvers<Response>();
  const sends: unknown[] = [];
  const ui = await mount(t, async (path, options) => {
    if (isDetail(path)) return json(room());
    if (path === "plugins/neko-plugin-dev-projects/api/projects/alpha/messages") {
      const body = JSON.parse(String(options?.body));
      sends.push(body);
      if (sends.length === 1) return first.promise;
      return json({ message: { ...base, ...body, id: 3, quoted_text: "服务端引用" } });
    }
    return json({ messages: [base, assistant], run_state: "idle", next_cursor: null });
  }, "#projects/alpha");
  await ui.click("引用我的消息");
  assert.equal(ui.host.querySelector(".quote-preview .quote")?.textContent, "我开工");
  await ui.click("取消引用");
  assert.ok(!ui.host.querySelector(".quote-preview"));
  await ui.click("引用助手回复");
  assert.ok(window.document.activeElement === ui.host.querySelector(".pr-compose textarea"), "reply must focus the composer");
  await ui.type(".pr-compose textarea", "继续");
  await ui.click("发送");
  assert.ok(!ui.host.querySelector(".quote-preview"));
  const bubble = ui.host.querySelector(".pr-message:last-child");
  assert.equal(bubble?.querySelector(".quote")?.textContent, "助手执行方案");
  assert.ok(!bubble?.querySelector(".pr-quote-action"));
  await act(async () => { first.reject(Error("网络错误")); });
  await ui.click("重发");
  const { request_id } = sends[0] as { request_id: string };
  assert.deepEqual(sends[0], { request_id, text: "继续", reply_to: 2, quoted_role: "assistant", quoted_text: "执行方案" });
  assert.deepEqual(sends[1], sends[0]);
  assert.ok(ui.host.querySelector(".pr-message:last-child") === bubble, "server echo must reuse the optimistic bubble");
  assert.equal(bubble?.querySelector(".quote")?.textContent, "助手服务端引用");
  assert.equal(ui.host.querySelectorAll(".pr-message").length, 3);
});

test("an incoming revision locks Gate choices until refreshed and notes bind to a single submission", async t => {
  const project = room();
  project.state.active_gate = {
    id: "g", kind: "plan", title: "发布", question: "发布吗？", status: "open", recommended_option_id: "changes",
    options: [{ id: "changes", label: "灰度", summary: "先观察" }], opened_at: "today", resolution_text: null, resolved_at: null,
  };
  const latest = Promise.withResolvers<Response>();
  const written = Promise.withResolvers<Response>();
  let reads = 0;
  const writes: unknown[] = [];
  const ui = await mount(t, async (path, options) => {
    if (path === scanPath) return json(project);
    if (path === snapshotPath) return ++reads === 1 ? json(project) : latest.promise;
    if (path.endsWith("/state")) {
      writes.push(JSON.parse(String(options?.body)));
      return written.promise;
    }
    return json({ messages: [], next_cursor: null, run_state: "idle" });
  }, "#projects/alpha");
  await ui.type(".pr-gate textarea", "旧版本说明");
  await ui.publish({ type: "project_updated", project_id: "alpha", slot_id: null, revision: 4, lifecycle: "needs_you" });
  assert.ok(ui.host.querySelector(".dc-option:disabled"));
  await ui.click("批准灰度");
  assert.equal(writes.length, 0);
  project.state.revision = project.summary.revision = 4;
  await act(async () => { latest.resolve(json(project)); });
  assert.equal(ui.host.querySelector(".pr-gate textarea")!.value, "");
  await ui.type(".pr-gate textarea", "  等待测试  ");
  await ui.click("要求修改");
  assert.deepEqual(writes, []);
  await ui.click("确认选择：要求修改");
  await ui.click("批准灰度");
  assert.deepEqual(writes, [{ expected_revision: 4, resolve_gate: {
    id: "g", status: "changes_requested", resolution_text: "等待测试",
  } }]);
  project.state.active_gate = null;
  await act(async () => { written.resolve(json(project)); });
  assert.ok(!ui.host.querySelector(".pr-gate"));
});

test("Squad shows native task mode, receipt details and evidence without marking manual checks verified", async t => {
  const project = team("alpha");
  Object.assign(project.slots[0], {
    task_mode: "design", stage: "coding", verification: ["类型检查通过"], assumptions: ["仅预览 25 行"],
    deliverables: [{ kind: "report", label: "设计稿", target: "./design.md", detail: "草案" }],
  });
  project.slots[1].continuity = "clean";
  project.state.criteria = [
    { id: "c1", text: "走查", verification_kind: "manual", verified_at: null, verified_by: null },
    { id: "c2", text: "合流", evidence: "abc123", verified_at: "today", verified_by: "core" },
  ];
  const ui = await mount(t, async path => isDetail(path) ? json(project) :
    json({ messages: [], run_state: "idle", next_cursor: null }), "#projects/alpha?slot=ui");
  const sheet = ui.host.querySelector("dialog")!;
  assert.match(sheet.textContent, /设计任务 · 编码阶段 · 空闲 · 独立工作区.*验证记录.*类型检查通过.*额外设定.*仅预览 25 行.*交付物.*report.*设计稿.*design.md.*草案/s);
  await act(async () => { sheet.querySelectorAll(".pr-tabs button")[2].click(); });
  assert.match(sheet.textContent, /审阅任务/);
  await ui.click("项目契约");
  const criteria = sheet.querySelectorAll(".pr-criterion");
  assert.match(criteria[0].textContent, /人工检查/);
  assert.ok(criteria[0].querySelector('[aria-label="待验收"]'));
  assert.match(criteria[1].textContent, /合并代码.*abc123.*core/);
});

test("inbox locks an outdated Gate during list refresh and lets the user retry lagging detail", async t => {
  const project = room();
  project.summary.lifecycle = "needs_you";
  project.state.active_gate = {
    id: "plan", kind: "plan", title: "上线", question: "继续吗？", status: "open", recommended_option_id: null,
    options: [], opened_at: "today", resolution_text: null, resolved_at: null,
  };
  const list = Promise.withResolvers<Response>();
  let lists = 0;
  const writes: unknown[] = [];
  const ui = await mount(t, async (path, options) => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return ++lists === 2 ? list.promise : json({ items: [project.summary] });
    if (path.endsWith("/state")) {
      writes.push(JSON.parse(String(options?.body)));
      project.state.active_gate = null;
    }
    return json(project);
  });
  await ui.publish({ type: "project_updated", project_id: "alpha", slot_id: null, revision: 4, lifecycle: "needs_you" });
  await ui.click("批准");
  assert.equal(writes.length, 0);
  await act(async () => { list.resolve(json({ items: [{ ...project.summary, revision: 4 }] })); });
  assert.ok(ui.host.querySelector(".dc-option:disabled"));
  assert.match(ui.host.textContent, /项目详情版本落后/);
  project.state.revision = project.summary.revision = 4;
  await ui.click("刷新");
  await ui.type(".pr-gate textarea", "仅限内测");
  await ui.click("批准");
  assert.deepEqual(writes, []);
  await ui.click("确认选择：批准");
  assert.deepEqual(writes, [{ expected_revision: 4, resolve_gate: { id: "plan", status: "approved", resolution_text: "仅限内测" } }]);
});

test("an exception is visible without a decision card or a detail request", async t => {
  const item = { ...summary("review", "exception"), attention_summary: "Review 受阻" };
  const ui = await mount(t, async path => {
    assert.ok(path.startsWith("plugins/neko-plugin-dev-projects/api/projects?"));
    return json({ items: [item] });
  });
  assert.match(ui.host.textContent, /存在异常/);
  assert.match(ui.host.querySelector('[data-lifecycle="exception"]')!.textContent, /Review 受阻/);
  assert.doesNotMatch(ui.host.textContent, /等你处理|还没有进行中的项目/);
});

test("import dialog switches to native threads with filters and submits thread_ids", async t => {
  const nowIso = new Date().toISOString();
  const oldIso = new Date(Date.now() - 10 * 86400 * 1000).toISOString();
  const threads: CodexImportCandidate[] = [
    {
      squad_id: "t-recent",
      kind: "thread",
      title: "近期活跃讨论",
      repo_path: "/work/Neko-agent",
      repo_name: "Neko-agent",
      anchor_thread_id: "t-recent",
      revision: 1,
      slot_count: 0,
      live_in_codex: true,
      already_imported: false,
      updated_at: nowIso,
      pinned: false,
      section_name: "AI学习",
    },
    {
      squad_id: "t-pinned",
      kind: "thread",
      title: "置顶长期线程",
      repo_path: "/work/workspace",
      repo_name: "workspace",
      anchor_thread_id: "t-pinned",
      revision: 1,
      slot_count: 0,
      live_in_codex: true,
      already_imported: false,
      updated_at: oldIso,
      pinned: true,
      section_name: null,
    },
  ];
  const writes: CodexImportPayload[] = [];
  const lightSummary: ProjectSummary = {
    ...summary("t-recent", "idle"),
    title: "近期活跃讨论",
    criteria_progress: { verified: 0, total: 0 },
    slot_pulse: [],
  };
  const ui = await mount(t, async (path, options) => {
    if (path.startsWith("plugins/neko-plugin-dev-projects/api/projects?")) return json({ items: writes.length ? [lightSummary] : [] });
    if (path.endsWith("/codex-candidates")) return json({ source_dir: null, items: [], threads });
    writes.push(JSON.parse(String(options?.body)));
    return json({ imported_count: 1, updated_count: 0, project_ids: ["t-recent"], items: [lightSummary] });
  });
  await ui.click("导入 Codex 小队");
  const dialog = ui.host.querySelector("dialog[open]")!;
  assert.match(dialog.textContent, /原生会话（2）/);
  assert.match(dialog.textContent, /近期活跃讨论/);
  assert.match(dialog.textContent, /置顶长期线程/);
  await ui.type('dialog input[type="search"]', "活跃");
  const boxes = dialog.querySelectorAll('input[type="checkbox"]');
  assert.equal(boxes.length, 1);
  await act(async () => { (boxes[0] as HTMLInputElement).click(); });
  await ui.click("确认导入");
  assert.deepEqual(writes, [{ thread_ids: ["t-recent"] }]);
  assert.doesNotMatch(ui.host.textContent, /验收 0\/0/);
  assert.match(ui.host.textContent, /Codex 会话/);
});
