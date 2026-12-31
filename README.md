# Neko Plugins

[![Registry Schema](https://img.shields.io/badge/registry-1.0-blue)](registry.json)
[![Neko Host](https://img.shields.io/badge/Neko-1.8.2-brightgreen)](https://github.com/Browallia/neko-agent)
[![SDK API](https://img.shields.io/badge/neko__plugin__sdk-1.5-teal)](docs/DEVELOPMENT.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-informational)](LICENSE)

这里是 **[Neko](https://github.com/Browallia/neko-agent)** 的官方开源插件仓库，收录经过安全审核的官方插件源码、安装包与插件开发规范。

### 3 步安装插件

1. 打开 Neko，进入 **「插件 → 安装外部插件」**；
2. 粘贴官方插件源地址（推荐）：
   ```text
   https://raw.githubusercontent.com/Browallia/neko-plugins/main/registry.json
   ```
   也可以直接填本仓库 GitHub 地址，或单个插件的本地文件夹路径（`plugins/<plugin-id>`）。
3. 选中需要的插件，在详情页确认权限清单与校验指纹后，点击安装并启用即可。

---

## 官方插件一览

以下 8 个官方插件均采用 MIT 开源协议。你可以在 Neko 插件中心安装和升级。

| 插件 | 版本 | 最低 Neko 版本 | 主要用途 |
| --- | --- | --- | --- |
| [**自定义主题**](plugins/neko-plugin-custom-theme/README.md) | `1.0.0` | `1.5.0` | 干净的外观底板，自由调配色、字体与界面质感；[跟做「和纸抹茶」](plugins/neko-plugin-custom-theme/docs/washi-matcha.md) |
| [**研发项目**](plugins/neko-plugin-dev-projects/README.md) | `2.6.8` | `1.8.1` | 告诉 Neko 目标就能创建项目。项目负责人可接手本机 Codex 会话里的工作，在独立会话中协调跨仓任务，汇报进展并整理验收依据。 |
| [**Git 协作**](plugins/neko-plugin-forge-collab/README.md) | `0.8.1` | `1.7.0` | 跟进 GitHub 和 GitLab 上的议题、合并请求、评审和自动检查。代码合入后，可以只提醒你，也可以按你的要求检查变更。 |
| [**苹果健康与健身记录**](plugins/neko-plugin-apple-health/README.md) | `0.7.4` | `1.5.0` | 同步 iPhone / Apple Watch 的健康记录并生成简报；WebDAV 仅限坚果云，也可使用 Webhook |
| [**安卓健康同步**](plugins/neko-plugin-android-health/README.md) | `0.1.0` | `1.5.0` | 同步安卓设备的睡眠、心率、血氧、步数与训练记录，生成每日和每周恢复简报；兼容 Health Connect 和小米运动健康导出数据 |
| [**Bark iOS 推送**](plugins/neko-plugin-bark/README.md) | `0.2.2` | `1.5.0` | 通过 Bark 把待办、复盘、子任务状态与安全审批提醒直接推送到 iPhone / iPad |
| [**多通道 Webhook 推送**（Multi-Channel Webhook Notify）](plugins/neko-plugin-webhook-notify/README.md) | `0.1.0` | `1.5.0` | 将提醒发送到飞书、企业微信、钉钉、Server酱、PushDeer、ntfy、Gotify 或通用 Webhook，按通道查看结果。[配置指南](plugins/neko-plugin-webhook-notify/docs/index.md) |
| [**接入自定义 AI 模型**](plugins/neko-plugin-custom-providers/README.md) | `0.2.3` | `1.5.0` | 接入兼容 API、本地模型网关或独立 Codex 账号；辅助模型路由须单独开启 |
| [**家庭主机远程连接**](plugins/neko-plugin-tunnel/README.md) | `0.3.1` | `1.6.0` | 支持 Tailscale 私网和 Cloudflare 公网连接，提供端到端探活与事件通知，默认不自启，公网启动须手动确认 |

本仓使用 **Neko v1.8.2** 验证全部插件；「研发项目」2.1.1 至少需要 v1.8.1。其他插件的最低宿主版本如表所示。升级时请核对宿主展示的权限差异与新包指纹。

---

## Neko 插件能做什么

![Neko 插件五大基础能力全景](assets/plugin-overview.png)

安装插件后，Neko 可以在下面 5 个场景里自然扩展能力，同时由主程序统一守住安全与隐私边界：

1. **和主会话自然交流**：插件自带工具（Tools），聊到相关需求时按需调用，帮你查数据或执行操作；高风险写操作与联网前会自动请你审批。
2. **自带专属分析 Skill**：为 Neko 补充某个领域的专业分析流程（如健康恢复复盘、多项目协作），安装即用。
3. **融入日报 / 周报与夜间复盘**：自动把进展与关键指标写进每日/每周简报；经你主动开启后，还能参与夜间 Dreaming 跨领域分析。
4. **独立页面与数据看板**：既能在聊天中弹出简洁看板，也能拥有沙箱隔离的独立工作台，并一键带上下文回主对话继续提问（绝不代发消息）。
5. **自动同步、事件与提醒**：支持接收外部 Webhook 推送或订阅系统事件，完成后台静默同步，并在需要你处理时向手机发送提醒。

---

## 快速开发入门

> **提交 PR 前必读**：向本仓库提交新插件或版本升级 PR 前，请先阅读 **[贡献指南 (`CONTRIBUTING.md`)](CONTRIBUTING.md)** 与 **[完整开发规范与协议手册 (`docs/DEVELOPMENT.md`)](docs/DEVELOPMENT.md)**（使用 AI 编程助手时请先让它阅读 **[`AGENTS.md`](AGENTS.md)**），并如实勾选 [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md)。

### 6 条核心开发原则

1. **只使用公开 SDK 并保持接口兼容**：Python 插件入口继承 `neko_plugin_sdk.PluginBase`，所有出站请求走 `ctx.http`，禁止导入 `backend.*` 或裸用 `requests` / `httpx`；跨插件仅通过宿主公开领域事件总线协作，事件与回调载荷只做向前兼容的增量扩展；纯外观主题使用 `static_theme`，不带代码入口或权限。
2. **避免随意新增底层机制**：优先复用现有领域事件、标准 `ctx.attention` / `ctx.continuations` / `DigestProvider` / `HostBridge v1` 与单一轮询周期，不要为了单个特例新开事件主题、跨进程桥接脚本、常驻循环或冗余表。
3. **先在本地过滤通知，保证幂等与限流**：外部轮询与事件上报必须使用稳定去重键与单调版本/游标，先在插件侧过滤自触发操作和重复通知并分批合并，遵守宿主配额与退避重试，关闭前确保在途写入完成；摘要回调只读本地缓存（≤ 3–4 秒）。
4. **最小权限与凭据保护**：在 `plugin.json` 中只声明实际需要的最小能力与网络范围，所有对话工具统一设为按需发现（`"exposure": "secondary"`）；凭据只存入 `ctx.secrets` 且绝不进入日志或提示词，外部载荷先脱敏再截断，外部文本按不可信数据隔离且绝不复制到指令字段。
5. **工作台默认沙箱隔离**：独立页面默认使用 `sandbox_iframe` 隔离，通过 `HostBridge v1` 与宿主通信，源码放 `ui_src/`、构建产物放 `ui/`。
6. **离线独立测试、遵守 SemVer、不改历史归档**：每个插件配齐离线单测与契约测试；设置页只展开主流程必填项；按 SemVer 递增版本号并保持四处一致，严禁修改 `dist/` 中的历史归档，也不要带入本机路径或私有环境信息。

### AI 一键开发 Prompt

将下方 Prompt 复制给 **Codex / Claude Code / Cursor**，填好需求并在本仓库目录运行：

```markdown
请在本仓库（Browallia/neko-plugins）中新建一个可发布的 Neko 插件。
开始写代码前，请先完整阅读 AGENTS.md、CONTRIBUTING.md 与 docs/DEVELOPMENT.md，严格遵循 Neko v1.8.2 的 Manifest 2.0 / SDK 1.5 规范与安全要求。

### 我的插件需求
- 插件 ID：neko-plugin-<领域短名>
- 插件名称：<中文名称>
- 核心功能：<说明数据源、主对话工具、看板/工作台，以及是否接入日报/周报/Dreaming>

### 交付要求
1. 在 `plugins/<plugin-id>/` 实现插件：使用 `schema_version: "2.0"`、按使用的宿主能力声明 `min_pa_version`，Python 入口继承 `neko_plugin_sdk.PluginBase`，外网请求统一走 `ctx.http`，工具全部声明为 `secondary`。
2. 如需轮询或事件上报，做好稳定去重键、本地过滤、分批限流与有序关闭；凭据仅存 `ctx.secrets`，外部输出先脱敏再截断，外部文本严格按不可信数据隔离；避免随意新增底层事件、桥接脚本或常驻循环。
3. 如需摘要，实现只读本地缓存的 `collect_digest(DigestRequest)` 并按规范声明 `digest.scopes` 与敏感度；如需独立工作台，默认采用 `sandbox_iframe` 并接入 `HostBridge v1`。
4. 补齐 `tests/` 独立离线单元测试与契约测试、插件根目录 `README.md` 与用户教程 `docs/`（禁 SVG 与占位图，不带入本机路径或隐私信息）。
5. 生成归档与双语目录并执行下方校验，严禁改动 `dist/` 的历史归档。
```

### 常用本地校验与打包命令

使用 Python 3.11、Node.js 22 和独立的 Neko v1.8.2 源码检出（`a8da2c199ba2144433c82ca9b55942f5eebd3b06`）。先安装宿主 Python 依赖与 `pytest`、`ruff`；不要对运行中的 Neko 实例执行插件集成测试。

```bash
export PA_HOST=/path/to/neko-agent
export PERSONAL_AGENT_HOME="$(mktemp -d)"
npm ci
npm ci --prefix "$PA_HOST/frontend"
npm run build:ui
python3 scripts/build_registry.py
python3 scripts/build_catalog.py
python3 scripts/build_registry.py --check
python3 scripts/build_catalog.py --check
python3 scripts/check_pr_redlines.py --base-ref origin/main
ruff check plugins scripts tests
pytest -q
npm run test:ui
"$PA_HOST/frontend/node_modules/.bin/playwright" install chromium
npm run test:layout
```

> 📖 **完整协议与字段细则**：请查阅 **[完整插件开发规范与协议文档 (docs/DEVELOPMENT.md)](docs/DEVELOPMENT.md)**（涵盖 Manifest 1.0/2.0 差异、全部能力与权限表、`neko_plugin_sdk 1.5`、`DigestProvider` 三层隐私控制、`HostBridge v1` 双向通信时序与发布流程）。

---

## 喵喵当铺 / Neko Bazaar 数据目录

[`catalog.json`](catalog.json) 是站点展示用的静态目录，不替代 `registry.json`。
条目顶层使用默认语言 `zh-CN`，`i18n.zh-CN` 和 `i18n.en` 各自包含完整展示字段。
名称、简介和分类维护在 [`scripts/catalog_metadata.json`](scripts/catalog_metadata.json)；
`docs_url` 指向配置指南，未指定时回退到插件 README。`readme_url` 始终指向插件 README。
作者与发行字段来自插件清单及安装索引；目录使用绝对下载地址，安装索引保留原相对路径。
`registry.json` 中的 `permissions` / `capabilities` 和目录中的双语权限说明仅供预览，安装确认仍以归档内的 `plugin.json` 为准。

不带 `--github-repo` 且不设置 `GITHUB_TOKEN` 时离线生成，下载量为 `null`。
使用 `python3 scripts/build_catalog.py --github-repo Browallia/neko-plugins` 或设置 `GITHUB_TOKEN` 可查询下载量；`--github-repo` 只指定统计仓库，不改变官方源码和下载链接。
统计为 GitHub Releases 中与当前或历史 `dist` 归档同名的资产下载次数之和，不含 Git 仓库直接下载，也不是安装次数；
无匹配资产或 API 查询失败时为 `null`，明确观测到零次时为 `0`。
`--check` 始终离线，核对源码、归档校验和及目录字段，只验证下载量的数据类型和语言间一致性，不重新取数。
`publish-catalog` 工作流将更新后的目录上传为 `neko-bazaar-catalog` artifact，不提交代码或部署站点。

## 许可证

本仓库采用 [MIT 协议](LICENSE)。
