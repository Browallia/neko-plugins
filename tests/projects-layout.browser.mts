// PA_HOST=<Neko checkout> [PLAYWRIGHT_CHANNEL=chrome] node --test tests/projects-layout.browser.mts
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import test from "node:test";
import { build } from "esbuild";
import { PROJECT_PLUGIN_ID, type Project } from "../plugins/neko-plugin-dev-projects/ui_src/projects-client.ts";

if (!process.env.PA_HOST) throw new Error("Set PA_HOST to the Neko host checkout");
const frontend = path.resolve(process.env.PA_HOST, "frontend");
const { chromium } = createRequire(path.join(frontend, "package.json"))("playwright");

test("packaged workbench in the host shell: light desktop, dark phone and narrow split view", async t => {
  const { outputFiles } = await build({
    nodePaths: [path.join(frontend, "node_modules")],
    bundle: true, write: false, outdir: "memory", jsx: "automatic",
    external: ["*.webp", "*.png", "*.svg"], define: { "process.env.NODE_ENV": '"production"' },
    stdin: {
      resolveDir: path.join(frontend, "src"), loader: "tsx",
      contents: `
        import "./styles/style.css";
        import "./components/plugins.css";
        import { useState } from "react";
        import { createRoot } from "react-dom/client";
        import { PluginWorkbench } from "./plugin-views/registry";
        const id = "${PROJECT_PLUGIN_ID}";
        const props = {
          slot: { id: "projects", label: "项目", plugin_id: id, route_hash: "#projects",
            entry: "ui/workbench.js", style: "ui/workbench.css", isolation: "trusted_esm" },
          plugin: { enabled: true, status: "active", manifest: { id, name: "项目", capabilities: ["api"] } },
          authSignal: new AbortController().signal, subscribeEvents: () => () => {}, revision: 1,
          api: (path, init) => fetch("/api/" + path, init)
        };
        function App() {
          const [hash, writeHash] = useState("#projects");
          return <div className="shell"><div className="workspace"><header>项目</header>
            <main className="workbench-main"><PluginWorkbench {...props} hash={hash} actions={{ writeHash }} /></main>
          </div></div>;
        }
        createRoot(document.getElementById("root")).render(<App />);
      `,
    },
  });
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1280, height: 820 } });
  page.setDefaultTimeout(5000);
  const errors: string[] = [];
  page.on("pageerror", (error: Error) => errors.push(error.message));
  const project: Project = {
    id: "alpha", title: "核对发布说明", goal: "核对发布说明中的所有链接", revision: 1, status: "waiting",
    summary: "已检查 [文档](https://example.org/docs) `v2`", blocker: "需要确认上线时间", next_step: "发布前复核" + "。后续安排".repeat(30), updated_at: "2026-09-01T10:00:00Z",
    tasks: [{ id: 5, title: "记录结果", status: "done" }], document: "## 范围\n" + "a".repeat(500),
    monitoring: { automatic: false, total: 1, items: [{ ref_key: "gitlab:gitlab.example.com:mix/backend:mr:485",
      title: "切换依赖", last_state: "opened", last_ci_status: "failed", checked_at: "2026-09-01T09:00:00Z" }] },
    tracks: [{ title: "网站", note: "核对链接", task_ids: [5], refs: ["backend!485", "https://example.org/" + "x".repeat(300)] }],
    criteria: [{ text: "核对结果", evidence: "#5 链接有效", verified: true }],
  };
  const prefix = `/api/plugins/${PROJECT_PLUGIN_ID}/`;
  const sent: string[] = [];
  await page.route("**/*", route => {
    const url = new URL(route.request().url());
    if (url.origin !== "http://localhost") return route.abort();
    if (route.request().method() === "POST") {
      sent.push(url.pathname);
      return route.fulfill({ json: {} });
    }
    if (route.request().method() !== "GET") return route.abort();
    if (url.pathname === "/") return route.fulfill({ contentType: "text/html", body: '<!doctype html><div id="root"></div>' });
    for (const ext of ["css", "js"]) {
      if (url.pathname === prefix + "ui/ui/workbench." + ext) {
        return route.fulfill({ path: `plugins/${PROJECT_PLUGIN_ID}/ui/workbench.${ext}` });
      }
    }
    if (url.pathname === prefix + "api/projects") return route.fulfill({ json: { items: [project,
      { ...project, id: "idle", title: "已检查链接", status: "idle", blocker: "", watch_status: "正在关注 3 条 Git 动态" },
      { ...project, id: "running", title: "运行项目", status: "running", blocker: "" },
      { ...project, id: "old", title: "旧项目", status: "archived", blocker: "" },
    ] } });
    if (url.pathname === prefix + "api/projects/alpha") return route.fulfill({ json: project });
    if (url.pathname === prefix + "api/projects/alpha/owner-route") return route.fulfill({ json: {
      revision: 0, override: null, effective_effort: "high",
      items: ["gpt-6.3-astra", "gemini-4-neon", "provider/channel/" + "long-model".repeat(10)].map(model =>
        ({ provider: "codex", model, efforts: ["low", "medium", "high", "xhigh"] })),
      global_availability: "available",
      global_default: { provider: "codex", model: "provider/channel/" + "long-model".repeat(10) },
    } });
    if (url.pathname === prefix + "api/projects/alpha/messages") return route.fulfill({ json: { items: [
      { id: 2, role: "system", text: "internal", created_at: project.updated_at, status: "done",
        changes: [{ ref: "gitlab:gitlab.example.com:mix/backend:mr:485", kind: "mr_attention", text: "请检查失败的测试" }] },
      { id: 1, role: "assistant", text: "请提供发布时间。", created_at: project.updated_at, status: "done" },
    ] } });
    return route.abort();
  });
  await page.goto("http://localhost/");
  await page.addStyleTag({ content: outputFiles.find(file => file.path.endsWith(".css"))!.text });
  await page.addScriptTag({ content: outputFiles.find(file => file.path.endsWith(".js"))!.text });
  const overflow = () => page.evaluate(() => [...document.querySelectorAll(
    ".pr-root, .pr-panes, .pr-work, .pr-head, .pr-owner, .pr-log, .pr-compose, .pr-inbox, .pr-list, .pr-row, .pr-row-hit, .pr-confirm, .pr-batch-bar, dialog",
  )].filter(node => node.scrollWidth > node.clientWidth + 1).map(node => node.className));
  const button = (name: string) => page.getByRole("button", { name, exact: true });
  await button("整理").waitFor();
  for (const width of [1280, 320, 540]) {
    await page.setViewportSize({ width: width === 320 ? width : 1280, height: width === 320 ? 620 : 820 });
    await page.evaluate(w => {
      document.documentElement.dataset.resolvedTheme = w === 320 ? "dark" : "light";
      document.querySelector<HTMLElement>(".workspace")!.style.cssText = w === 540 ? "flex:none;width:540px" : "";
    }, width);
    assert.deepEqual(await overflow(), []);
    assert.equal(await page.locator("button button").count(), 0);
    const quick = button("归档 已检查链接");
    const box = (await quick.boundingBox())!;
    assert.ok(box.width >= 40 && box.height >= 40);
    await quick.click();
    await button("确认归档").waitFor();
    assert.deepEqual(await overflow(), []);
    await button("取消").click();
    await page.locator(".pr-archive summary").click();
    await button("恢复 旧项目").click();
    assert.deepEqual(await overflow(), []);
    await button("取消").click();
    await page.locator(".pr-archive summary").click();
    await button("整理").click();
    await button("选本轮结束 (1)").click();
    assert.deepEqual(await overflow(), []);
    await button("归档所选 (1)").click();
    assert.deepEqual(await overflow(), []);
    await button("完成").click();
  }
  await page.locator(".workspace").evaluate(node => node.removeAttribute("style"));
  await page.getByText(project.title, { exact: true }).click();
  await page.getByText("请提供发布时间。").waitFor();
  await page.locator(".pr-track-line").getByText("CI 失败").waitFor();
  await page.locator(".pr-track-line").click();
  await page.locator(".pr-git").getByText("CI 失败").waitFor();
  const overview = page.locator(".pr-overview");
  assert.equal(await overview.getByRole("link", { name: "文档" }).getAttribute("href"), "https://example.org/docs");
  assert.equal(await overview.locator("code").first().textContent(), "v2");
  assert.equal(await overview.locator(".pr-tracks a").last().textContent(), "example.org");
  await overview.getByText("最近动态").click();
  await overview.getByText("请提供发布时间。").waitFor();
  assert.equal(await overview.getByText("internal").count(), 0);
  await overview.getByText("最近动态").click();
  await page.getByText("请检查失败的测试").waitFor();
  const background = () => page.locator(".pr-root").evaluate(node => getComputedStyle(node).backgroundColor);
  await page.getByRole("button", { name: "引用助手回复" }).click();
  const input = page.getByLabel("项目消息");
  await input.fill("核实反馈");
  await input.press("Shift+Enter");
  assert.ok((await input.inputValue()).includes("\n"));
  const supportsInput = readFileSync(path.join(frontend, "src/plugin-views/host-bridge.ts"), "utf8").includes("trustedInput");
  const normal = prefix + "api/projects/alpha/messages";
  const trusted = supportsInput ? `/api/session-input/${PROJECT_PLUGIN_ID}/projects/alpha/messages` : normal;
  const command = "查阅 codex://threads/01a22222-1122-7788-8888-012345678abc";
  for (const method of ["quoted", "enter", "click"]) {
    await input.fill(command);
    const response = page.waitForResponse(r => r.request().method() === "POST");
    if (method === "click") await page.getByRole("button", { name: "发送", exact: true }).click();
    else await input.press("Enter");
    await response;
    await page.waitForFunction(() => document.querySelector<HTMLTextAreaElement>(".pr-compose textarea")?.value === "");
  }
  assert.deepEqual(sent, [normal, trusted, trusted]);
  await page.getByRole("button", { name: "编辑文档" }).click();
  await page.getByRole("button", { name: "预览", exact: true }).click();
  await page.locator(".pr-document .md-h").waitFor();
  await page.getByRole("button", { name: "取消编辑" }).click();
  const light = await background();
  await page.getByLabel("项目负责人模型").click();
  await page.getByLabel("推理强度").getByText("Medium").waitFor();
  assert.deepEqual(await overflow(), []);
  if (process.env.NEKO_PREVIEW_DIR) await page.locator(".pr-chat").screenshot({
    path: process.env.NEKO_PREVIEW_DIR + "/picker-desktop.png",
  });
  await page.keyboard.press("Escape");
  assert.deepEqual(await overflow(), []);
  assert.ok(await page.locator(".pr-work").isVisible());
  assert.ok(await page.locator(".pr-chat").isVisible());
  await page.evaluate(() => { document.documentElement.dataset.resolvedTheme = "dark"; });
  await page.setViewportSize({ width: 320, height: 620 });
  assert.notEqual(await background(), light);
  assert.ok(await page.locator(".pr-chat").isHidden());
  assert.deepEqual(await overflow(), []);
  await overview.getByRole("button", { name: "查看完整下一步" }).click();
  assert.deepEqual(await overflow(), []);
  await overview.getByRole("button", { name: "收起下一步" }).click();
  assert.equal(await page.locator(".pr-head .pr-line button:visible").count(), 2);
  assert.ok((await page.locator(".pr-head .pr-line").boundingBox())!.height <= 48);
  await page.getByRole("button", { name: "更多项目操作" }).click();
  await page.getByRole("dialog", { name: "项目操作" }).waitFor();
  assert.deepEqual(await overflow(), []);
  await page.getByRole("button", { name: "Codex 会话" }).click();
  await page.getByLabel("本机 Codex 会话 ID").fill("01a22222-1122-7788-8888-012345678abc");
  assert.deepEqual(await overflow(), []);
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "项目会话" }).click();
  await page.getByLabel("项目消息").fill("明天下午");
  await page.getByLabel("项目负责人模型").click();
  await page.getByLabel("推理强度").getByText("Medium").waitFor();
  assert.deepEqual(await overflow(), []);
  if (process.env.NEKO_PREVIEW_DIR) await page.locator(".pr-chat").screenshot({
    path: process.env.NEKO_PREVIEW_DIR + "/picker-phone.png",
  });
  await page.keyboard.press("Escape");
  assert.deepEqual(await overflow(), []);
  await page.getByRole("button", { name: "项目进展" }).click();
  assert.ok(await page.locator(".pr-chat").isHidden());
  await page.setViewportSize({ width: 1280, height: 700 });
  await page.locator(".workspace").evaluate(node => { node.style.cssText = "flex:none;width:540px"; });
  await page.getByRole("button", { name: "项目会话" }).click();
  assert.equal(await page.getByLabel("项目消息").inputValue(), "明天下午");
  await page.setViewportSize({ width: 360, height: 680 });
  await page.locator(".workspace").evaluate(node => node.removeAttribute("style"));
  await page.getByRole("button", { name: "返回项目列表" }).click();
  project.waiting_for_check = true;
  project.checks = [{ operation_id: "write", execution_id: "turn", label: "更改 Git 关注",
    location: "Git 关注列表", message: "核对 " + "a".repeat(150), created_at: project.updated_at }];
  await page.setViewportSize({ width: 320, height: 620 });
  await page.getByText(project.title, { exact: true }).click();
  await button("核对操作").click();
  await button("已核对并继续").waitFor();
  assert.deepEqual(await overflow(), []);
  await button("稍后核对").click();
  await button("核对操作").waitFor();
  await button("返回项目列表").click();
  await page.setViewportSize({ width: 360, height: 680 });
  await page.getByRole("button", { name: "新建项目" }).click();
  await page.getByLabel("项目目标").fill("核对链接");
  assert.deepEqual(await overflow(), []);
  await page.getByRole("button", { name: /添加工作目录/ }).click();
  await page.getByLabel("工作目录 1", { exact: true }).fill("/Users/me/Projects/MixCode");
  await page.getByRole("button", { name: /添加工作目录/ }).click();
  await page.getByLabel("工作目录 2", { exact: true }).fill("/Users/me/Projects/sdk");
  await page.getByRole("button", { name: "设为默认" }).click();
  assert.equal(await page.getByLabel("工作目录 1", { exact: true }).inputValue(), "/Users/me/Projects/sdk");
  assert.deepEqual(await overflow(), []);
  assert.deepEqual(errors, []);
});
