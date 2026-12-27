// Optional NEKO_PREVIEW_DIR writes review images of the actual components.
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import path from "node:path";
import test from "node:test";
import { build } from "esbuild";

if (!process.env.PA_HOST) throw new Error("Set PA_HOST to the Neko host checkout");
const frontend = path.resolve(process.env.PA_HOST, "frontend");
const { chromium } = createRequire(path.join(frontend, "package.json"))("playwright");

test("the same update in a reminder and an overview, without any integration", async t => {
  const { outputFiles } = await build({
    bundle: true, write: false, outdir: "memory", jsx: "automatic",
    external: ["*.webp", "*.png", "*.svg"], define: { "process.env.NODE_ENV": '"production"' },
    nodePaths: [path.join(frontend, "node_modules")],
    alias: { react: path.join(frontend, "node_modules/react"), "@neko/host-ui": path.join(frontend, "src/components/markdown.tsx"),
      "@attention": path.join(frontend, "src/components/attention-cards.tsx") },
    stdin: {
      resolveDir: path.resolve("plugins/neko-plugin-dev-projects/ui_src"), loader: "tsx",
      contents: `
        import "${path.join(frontend, "src/styles/style.css")}";
        import "./projects.css";
        import { createRoot } from "react-dom/client";
        import { AttentionCards } from "@attention";
        import { ProjectWork } from "./project-work";
        const source = "[访谈纪要](https://example.org/" + "a".repeat(180) + ")";
        const card = { source_label: "春季产品上线", title: "用户访谈已完成",
          summary: source + "已整理好。三位用户都提到注册步骤难找，已将入口检查加入上线清单。",
          status_label: "暂无需你处理", deep_link: "#projects/alpha", receipts: [] };
        const project = { goal: "在开放注册前，确认新用户能顺利完成首次使用。",
          updated_at: "2026-03-18T04:44:00Z", status: "idle", tasks: [], criteria: [],
          summary: "正在核对上线清单。访谈已完成。", next_step: "验证注册入口后，提交清单请你验收。",
          tracks: [{ title: "用户访谈", note: "已完成 3 场访谈", refs: [source], task_ids: [] },
            { title: "注册体验", note: "正在核对入口和引导文案", refs: [], task_ids: [] }] };
        createRoot(document.getElementById("root")).render(<div id="pair">
          <section><h2>主会话提醒</h2><AttentionCards cards={[card]} timestamp="12:44" /></section>
          <section><h2>项目概览</h2><div className="pr-root"><ProjectWork project={project}
            recent={[{ id: 1, created_at: project.updated_at, text: card.title }]} /></div></section>
        </div>);
      `,
    },
  });
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL });
  t.after(() => browser.close());
  const page = await browser.newPage({ timezoneId: "Asia/Shanghai" });
  const errors: string[] = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.route("**/*", route => route.fulfill({ contentType: "text/html", body: '<!doctype html><div id="root"></div>' }));
  await page.goto("http://localhost/");
  await page.addStyleTag({ content: outputFiles.find(file => file.path.endsWith(".css"))!.text });
  await page.addStyleTag({ content: `
    #pair { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 390px), 1fr));
      gap: 24px; padding: 3vw; width: 100%; background: var(--bg-canvas); align-items: start; }
    #pair > section { min-width: 0; }
    #pair h2 { font-size: 14px; color: var(--text-secondary); margin-bottom: 12px; }
    #pair .pr-root { --inset: 20px; height: auto; border: 1px solid var(--border-subtle); border-radius: var(--radius-lg); }
    #pair .pr-work { padding-bottom: 0; }
    #pair .pr-document { display: none; }
  ` });
  await page.addScriptTag({ content: outputFiles.find(file => file.path.endsWith(".js"))!.text });
  await page.locator(".pr-overview").waitFor({ timeout: 5000 });
  await page.locator(".pr-tracks summary").first().click();
  assert.equal(await page.locator(".pr-brief h4").innerText(), "正在核对上线清单。");
  assert.equal(await page.locator(".pr-badge").count(), 0);
  const links = page.getByRole("link", { name: "访谈纪要" });
  assert.equal(await links.count(), 2);
  assert.equal(await links.first().getAttribute("href"), await links.last().getAttribute("href"));
  await page.locator(".pr-tracks summary").first().click();
  assert.doesNotMatch(await page.locator("#pair").innerText(), /https:|插件提醒|Git/);
  for (const [width, theme] of [[1080, "light"], [1080, "dark"], [390, "light"], [390, "dark"], [320, "dark"]] as const) {
    await page.setViewportSize({ width, height: 950 });
    await page.evaluate(value => { document.documentElement.dataset.resolvedTheme = value; }, theme);
    assert.deepEqual(await page.locator("#pair, .attention-card, .pr-work, .pr-track-line").evaluateAll(
      nodes => nodes.filter(n => n.scrollWidth > n.clientWidth + 1).map(n => n.className)), []);
    if (process.env.NEKO_PREVIEW_DIR) await page.locator("#pair").screenshot({
      path: path.join(process.env.NEKO_PREVIEW_DIR, "update-" + width + "-" + theme + ".png"),
    });
  }
  assert.deepEqual(errors, []);
});
