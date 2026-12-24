# Neko Plugins

[![Registry Schema](https://img.shields.io/badge/registry-1.0-blue)](registry.json)
[![Neko Host](https://img.shields.io/badge/Neko-1.4.0-brightgreen)](https://github.com/Browallia/neko-agent)
[![License: MIT](https://img.shields.io/badge/license-MIT-informational)](LICENSE)

**[Neko](https://github.com/Browallia/neko-agent) 官方开源插件市场与插件开发规范仓库。**

本仓库统一维护官方可独立安装的插件源码、可复现打包归档（`dist/`）、宿主可读发布索引（`registry.json`）以及面向开发者和 AI 编程助手的插件开发标准。

插件协议以「**主会话轻量**」为核心底盘（零新增常驻子进程、工具全部 `secondary` 按需发现、Skill 索引严格控预算、看板 HTML 不进入主模型上下文），现已落地 **12 项能力** 与声明式权限，分为三组：

- **数据与自动化（`tools`、`webhooks`、`hooks`、`service`、`channel`）**：二级工具调用、受鉴权回调入口、10 类宿主领域事件异步订阅、看门狗托管的后台进程与去重通知通道；
- **智能与聚合（`skills`、`digest` / 旧版 `briefing`、`views`、`runtime_provider`）**：只读热加载的领域 Skill、每日/每周简报与历史回看、原生声明式 + 严格离线沙箱 HTML 双模式看板，以及接入主聊与子任务路由的动态模型执行器；
- **工作台与主会话联动（`api`、`attention`、`ui_slots` / `workspace.nav`）**：宿主同鉴权的插件 HTTP API、四级主会话提醒/决策卡与侧栏独立前端工作台。

无论你想接入**自定义模型网关、多项目研发协作、苹果健康、股票/投资持仓、个人记账、阅读笔记、通知推送、内网穿透还是服务器监控**，都可以按同一套声明式契约快速构建并分发插件。

---

## 快速开始（用户向）

打开 Neko 界面，进入 **「插件 → 安装外部插件」**，选择任意一种来源安装：

1. **官方索引（推荐）**：填写本仓库公开索引地址：
   ```text
   https://raw.githubusercontent.com/Browallia/neko-plugins/main/registry.json
   ```
   即可直接浏览并一键安装最新官方插件（也可填写本地签出目录中的 `registry.json` 路径）。
2. **GitHub 仓库**：填写 `https://github.com/Browallia/neko-plugins` 并指定目标插件 ID。
3. **本地目录**：填写仓库根目录并指定插件 ID，或直接填写单个插件子目录 `<path-to-neko-plugins>/plugins/<plugin-id>`。

> **安全与启用提示**：安装后请在插件详情页核对 **SHA-256 代码指纹** 与 **权限清单**，确认无误再启用。宿主会复制一份独立快照到自身安装目录并拒绝符号链接；从市场安装的外置插件均按非内置包校验信任与工具风险。`workspace.nav` 在 Manifest 2.0 中默认使用 `sandbox_iframe`；显式选择 `trusted_esm` 的工作台与宿主同源，启用前务必确认来源可信。

---

## 官方插件清单

5 个官方插件均采用 MIT 协议。两个 Manifest 2.0 试点需要 **Neko 1.4.0+**，其余三个保留 **1.3.0+**；`dist/` 保留历史版本。

| 插件 | 最新版本 | 最低宿主版本 | 核心能力 | 亮点与适用场景 |
| --- | --- | --- | --- | --- |
| [**研发项目与桌面伴侣**](plugins/neko-plugin-dev-projects/README.md)<br>`neko-plugin-dev-projects` | `1.2.0` | `1.4.0` | `api` `attention` `ui_slots` `tools` `skills` `digest` | 为多项目研发提供独立「项目」工作台、Squad V2 协作槽位与 Git Worktree 安全合流，联动主会话跨端决策卡，并支持桌面原生选模、成员会话自动收口与 MCP 桥。 |
| [**苹果健康与健身记录**](plugins/neko-plugin-apple-health/README.md)<br>`neko-plugin-apple-health` | `0.7.0` | `1.4.0` | `webhooks` `tools` `ui_slots` `skills` `views` `digest` | 本地同步苹果健康与体能训练（支持 Health Auto Export 坚果云 WebDAV、直连 Webhook 推送与历史归档导入），自带日常/周度健康分析 Skill、声明式概览看板 + 离线睡眠节律看板，以及每日/每周健康简报。 |
| [**Bark iOS 推送**](plugins/neko-plugin-bark/README.md)<br>`neko-plugin-bark` | `0.2.0` | `1.3.0` | `channel` `hooks` `tools` `ui_slots` | 通过 Bark 向 iPhone/iPad 发送 iOS 原生系统提醒，支持待办、复盘、子任务状态、选择确认与安全审批分类推送。 |
| [**自定义模型与代理（Custom Providers）**](plugins/neko-plugin-custom-providers/README.md)<br>`neko-plugin-custom-providers` | `0.2.0` | `1.3.0` | `runtime_provider` `tools` `ui_slots` `views` | 接入 OpenAI / Anthropic 兼容中转站、本地模型网关及宿主托管的独立 Codex Profile（最多 16 个动态实例），通过插件 Vault 隔离管理凭证，供主聊与后台子任务选择及模型发现。 |
| [**家庭主机远程连接**](plugins/neko-plugin-tunnel/README.md)<br>`neko-plugin-tunnel` | `0.2.0` | `1.3.0` | `service` `tools` `ui_slots` | 零服务器成本的家庭主机远程 HTTPS 隧道（支持 Cloudflare Tunnel 与 Tailscale Serve），提供一键启停、安全自检与手机扫码连接。 |

---

## Manifest 2.0 试点（Neko 1.4.0）

- **摘要**：在 `digest.scopes` 声明 `daily`、`weekly` 或 `dreaming`，实现 SDK 的 `collect_digest(DigestRequest)`。日报/周报卡片可通过 `deep_link` 回到本插件工作台，或用 `detail_view` 打开宿主看板。`DigestItem.dedup_keys` 只消重同插件的摘要级提醒，不影响决策卡。
- **Dreaming**：`DigestItem.facts` 仅在 `include_facts=True` 时生成，使用稳定 `fact_id`，每条不超过 120 字。健康事实标记为 `personal`，用户开启参与后才采集，不进入普通简报卡片；研发事实只包含计数。
- **工作台**：项目插件留在 `trusted_esm`，通过宿主注入的 [HostBridge v1](plugins/neko-plugin-dev-projects/ui_src/workbench-bridge.d.ts) 使用作用域 API、事件和存储。「问 Neko」仅暂存主聊草稿，不发送消息。

下方保留 Manifest 1.0 开发规范，适用于继续兼容 Neko 1.3.0 的插件。两个版本共用 `registry_version: "1.0"`。

---

## 1 分钟用 AI Agent 开发你的专属插件

Neko 插件契约完全声明式、可静态校验。你可以把下面这段 Prompt 直接复制给 **Claude Code、Codex、Cursor** 等 AI 编程助手，替换最上方「我的插件需求」后，即可自动生成符合 **Neko 1.3.0** 规范的完整插件脚手架、用户图文教程与集成测试。

> 建议在已签出本仓库的目录中运行，并将 `PA_HOST` 指向本地 [Neko](https://github.com/Browallia/neko-agent) 源码仓库以便 Agent 直接跑通校验与单测。

```markdown
请在本仓库（Browallia/neko-plugins）中，严格按照根目录 README.md 的「Neko 1.3.0 插件开发规范」，为我新建一个可直接发布的 Neko 插件。

### 我的插件需求
- 插件 ID：neko-plugin-<你的领域短名，如 portfolio / ledger / reading / provider>
- 插件名称：<中文名称>
- 核心场景：<用 2-4 句话说明数据源或模型接口、同步/查询方式、想在对话中问什么、看板或工作台要展示什么、每日/每周简报要总结什么>

### 必须落实的工程与规范要求
1. **目录、清单与 SDK 导入红线（`plugins/<plugin-id>/`）**：
   - 生成 `plugin.json`（`schema_version: "1.0"`，`min_pa_version: "1.3.0"`）、`plugin.py`（继承 `neko_plugin_sdk.PluginBase`）、`LICENSE`（MIT）和开发者向 `README.md`。
   - **SDK 导入红线**：只从 `neko_plugin_sdk` 导入宿主类型与纯函数，不导入 `backend.*`；插件出站请求用 `ctx.http`，不要创建裸 HTTP 客户端。
   - 遵循最小权限原则；所有工具均为 `"exposure": "secondary"`，全名 `plugin__<plugin-id>__<tool-name>` ≤ 64 字符，准确声明 `risk_level`、`uses_network` 与 `side_effect`。
2. **简洁配置页**：
   - 默认展开区只放主路径必填字段，低频项放入 `"x-tier": "advanced"` 或 `"x-collapsed": true`；多模式场景用 `x-visible-when` / `x-required-when` 动态显隐；多选字段使用 `type: "array"` + `items.enum`；动作按钮分 `primary` / `secondary`，禁止把长教程或大段代码塞进表单描述。
3. **文档严格分离（用户向 `docs/` vs 开发者向 `README.md`）**：
   - 在 `docs/` 下编写面向普通用户的最短上手教程（每步 ≤ 3 行，按模式分 `topics` 与 `match_config`），并在 `plugin.json` 中声明 `docs`。
   - 严禁生成或引用占位截图；图片未就绪时先留纯文字清晰步骤。
4. **插件自带 Skill（`bundled_skills`，按需）**：
   - 在 `skills/` 下提供 1–2 个 Skill 文件（`.md`，单文件 ≤ 16 KiB，首行带 JSON 注释元数据 `<!-- {"title":..., "trigger":..., "executor":...} -->`），做到确定性计算由 `tools` 输出、Skill 只负责工具发现（`search_tools`）与调用编排、缺数据降级、异常交叉验证与免责声明。
5. **双模式看板（`views`，按需）与周期简报（`briefing`，按需）**：
   - 看板优先实现 `mode: "declarative"` 主看板（6 种标准组件，开启 `quick_entry` 与 `default_live_render: true`）；自定义复杂图表再增加 `sandbox_html`（严格离线零外链、无禁用标签、使用 `--neko-*` 变量、≤ 256 KiB、提供 `fallback_markdown`）。核心工具可返回 `_ui_view` 引用，禁止把 HTML 塞入普通数据字段。
   - 简报实现 `build_briefing_section`，支持 `daily` / `weekly` 及 `supports_history: true`，只读本地存储（≤ 3 秒），妥善处理空数据与历史日期场景。
6. **工作台、插件 API 与主会话提醒（1.2.0+，按需）**：
   - 需要独立交互界面时使用 `ui_slots`（`workspace.nav`）+ `api`（`get_api_router()`）+ `attention`（`ctx.attention`，须配套 `attention:publish` 权限）；前端源码放 `ui_src/`（打包脚本会自动排除），编译产物输出至 `ui/*.js` 与 `ui/*.css`（单文件 ≤ 512 KiB）。
7. **动态模型执行器（`runtime_provider`，按需，1.1.0+）**：
   - 声明 `capabilities: ["runtime_provider"]`、`permissions: ["runtime:provider", "secrets:own"]` 与顶层 `runtime_providers`（需 Codex Profile 时增加 `supports_codex_profile: true` 与 `"runtime:codex_profile"`，严禁申请 `process:spawn:codex`），动态密钥仅存 `ctx.secret_vault`。
8. **验证与打包流程**：
   - 在 `tests/` 下编写集成测试，覆盖清单校验、核心工具、配置校验及已启用能力的契约边界；
   - 运行 `python3 scripts/build_registry.py` 更新 `dist/` 与 `registry.json`，并用 `python3 scripts/build_registry.py --check` 复核；
   - 运行 `ruff check plugins scripts tests` 与 `pytest -q` 直至全部通过。
```

---

## 仓库目录结构

```text
neko-plugins/
├── plugins/
│   └── <plugin-id>/            # 目录名必须与 plugin.json 的 id 完全一致
│       ├── plugin.json         # 插件清单（契约、能力与权限声明）
│       ├── plugin.py           # 入口模块（继承 neko_plugin_sdk.PluginBase）
│       ├── LICENSE             # 独立许可证
│       ├── README.md           # 开发者向文档（架构、契约、联调、二次开发）
│       ├── skills/             # 可选：插件自带 Skill（*.md，需 capabilities: ["skills"]）
│       ├── ui/                 # 可选（1.2.0+）：工作台编译后产物（*.js / *.css，单文件 ≤ 512 KiB）
│       ├── ui_src/             # 可选（1.2.0+）：工作台前端源码（TSX/CSS，打包进 dist/ 时自动排除）
│       └── docs/               # 推荐：用户向简洁图文教程
│           ├── guide.md        # 入口文档（按 plugin.json docs.entry 指向）
│           └── assets/         # 真实脱敏截图（PNG / JPEG / WebP）
├── dist/                       # scripts/build_registry.py 生成的可复现 tar.gz 归档
├── registry.json               # 宿主可读插件索引（版本、下载地址、SHA-256）
├── scripts/
│   ├── build_registry.py       # 确定性打包与索引生成/校验脚本（支持 --check）
│   └── build_dev_projects_ui.mjs # Dev Projects 工作台前端构建脚本
├── tests/                      # 基于宿主 PluginManager 的集成与契约测试
└── pyproject.toml              # pytest 与 ruff 配置
```

---

## Neko 1.3.0 插件开发规范

本节对齐 **Neko 1.3.0** 宿主源码（`manifest.py`、`sdk.py`、`manager.py`、`views.py`、`docs.py` 及前端工作台/配置页渲染器）中实际生效的协议规则。开发新插件、更新现有插件或让 AI 生成代码时均须遵守。

### 1. 清单契约、能力门禁与最小权限（`plugin.json`）

#### 1.1 基础与运行时约束

| 约束维度 | 硬性要求 |
| --- | --- |
| **基础标识** | `schema_version` 固定 `"1.0"`；`id` 匹配 `^[a-z0-9][a-z0-9-]{2,47}$` 且与目录名一致；`name` / `description` / `license` 非空且 ≤ 160 字；`author` 为 `{"name": "..."}`。 |
| **版本与运行时** | `version` / `min_pa_version` 为合法 SemVer（预发布数字禁前导零），`min_pa_version` 必须不低于所用能力的最低宿主版本；`runtime` 固定 `{"type": "python_inproc", "entry": "module:Class", "timeout_sec": 15}`（`Class` 继承 `PluginBase`，超时 `1–120` 秒）。 |
| **快照与包体限制** | 下载归档 ≤ `24 MiB`，解压包体 ≤ `48 MiB`，文件数 ≤ `4096`；宿主按内容计算 SHA-256 指纹并在独立模块命名空间加载；禁软链、隐藏目录与 `__pycache__`。 |
| **能力声明一致** | 顶层声明了 `channels`、`hooks`、`tools`、`ui_slots`、`webhooks`、`bundled_skills`、`views`、`briefing`、`runtime_providers` 中的任一项时，必须在 `capabilities` 中声明对应能力（`runtime_providers` 对应 `runtime_provider`）。 |
| **故障熔断机制** | 插件运行期（Hook、工具调用等）连续失败达到 **`FAILURE_LIMIT = 5`** 次时，宿主自动将插件熔断降级为 `degraded`，停止继续派发调用，避免拖垮主会话。 |
| **凭证安全** | `x-secret` 字段禁设 `default`/`enum`/`const`；严禁向日志、状态面板、简报、视图或普通配置中回显明文密钥。 |

#### 1.2 12 项能力与最低宿主版本矩阵

| 能力（`capabilities`） | 顶层清单字段 | 宿主接口 / 入口 | 最低宿主版本 | 实际生效范围与硬限制 |
| --- | --- | --- | --- | --- |
| `tools` | `tools[]` | `invoke_tool(name, args)` | `0.5.0+` | 强制 `exposure: "secondary"`；全名 `plugin__<id>__<name>` ≤ 64 字；支持 `_ui_view` 剥离（单条消息 ≤ 2 张 `ui_cards`）。 |
| `hooks` | `hooks[]` | `async def <handler>(event, data)` | `0.5.0+` | 需匹配 `events:subscribe:<pattern>`；每插件独立 `asyncio.Queue(maxsize=64)` 异步消费；支持 `filter` 精确键值匹配。 |
| `channel` | `channels[]` | `NotificationChannel.send/test_connection` | `0.5.0+` | 通过 `ctx.deliver_with_dedup` 写入 `plugin_delivery_log` 表做 30 天去重与 180 秒租约。 |
| `ui_slots` | `ui_slots[]` | `settings.panel` / `settings.status_card` / `workspace.nav` | `0.5.0+`（`workspace.nav` 须 `1.2.0+`） | `settings.status_card` 需 `renderer: "status_panel"` 并调用 `get_status_panel()`；`workspace.nav` 挂载侧栏工作台（`ui/*.js` + `ui/*.css`，单文件 ≤ `512 KiB`）。 |
| `service` | — | `ctx.services.spawn(...)` | `0.6.0+` | 搭配 `process:spawn:<binary>`；经看门狗托管进程生命周期（主进程退出自动回收），隔离代理与宿主 Token，禁凭证进 `argv`。 |
| `webhooks` | `webhooks[]` | `async def <handler>(WebhookRequest)` | `0.8.0+` | 挂载 `POST /api/plugins/<id>/webhooks/<endpoint>`；仅支持 `bearer_secret`；包体默认 `2 MiB`/上限 `10 MiB`，限流默认 `60`/上限 `600` 次/分。 |
| `skills` | `bundled_skills[]` | 静态文件 `skills/*.md` | `0.9.0+` | 单插件 ≤ 4 个、单文件 ≤ `16 KiB`；命名空间 `<plugin_id>:<slug>` 只读热加载，接入主聊 Skill 索引总预算。 |
| `briefing` | `briefing` | `async def build_briefing_section(BriefingRequest)` | `0.9.0+` | 支持 `daily`（`target_offset_days` `-30..0`，默认 `-1`）与 `weekly`；硬超时 **`3.0s`**；`metrics ≤ 4`、`highlights ≤ 3`、`alerts ≤ 3`、`sparkline ≤ 31`。 |
| `views` | `views[]` | `async def render_view(view_id, params, ViewRenderContext)` | `0.9.0+` | 单插件 ≤ 8 个；支持 `declarative`（6 种组件，≤ 12 块）与 `sandbox_html`（≤ `256 KiB`、严格离线 CSP、实时主题同步）。 |
| `runtime_provider` | `runtime_providers` | `async def get_runtime_providers()` | `1.1.0+` | 需 `runtime:provider`，动态最多 `1–32`（默认 16）实例；支持 `ctx.codex_profiles` 与 `ctx.secret_vault`；接入主聊与子任务路由。 |
| `api` | — | `get_api_router() -> APIRouter` | `1.2.0+` | 挂载 `/api/plugins/<id>/api` 与 `/api/plugins/<id>/api/{subpath:path}`，沿用宿主鉴权并对文本/JSON 响应做流式凭证脱敏。 |
| `attention` | — | `ctx.attention.upsert/resolve` + `resolve_attention_decision` | `1.2.0+` | 须与 `attention:publish` 成对声明；4 级语义（`badge`/`digest`/`followup`/`decision`），`followup` 永不触发主模型。 |

#### 1.3 主会话工具契约与风险升格规则（`tools`）

- **命名与暴露**：所有插件工具必须声明 `"exposure": "secondary"`（不占主会话首屏工具槽位，由模型通过 `search_tools` 按需发现）；`tool.name` 匹配 `^[a-z][a-z0-9_]{0,47}$`，全名 `plugin__<plugin-id>__<tool-name>` **≤ 64 字符**；参数 Schema 为自包含 Draft 2020-12 `object`（禁 `$ref`）。
- **风险与副作用字段**：除 `risk_level`（`L0` 只读 / `L1` 常规写 / `L2` 高影响需确认）外，清单还校验：
  - `uses_network`（布尔，默认 `false`）：该工具调用过程是否发起外部网络请求；
  - `side_effect`（`"none"` / `"write"` / `"external_write"`，默认 `"none"`）：是否修改本地状态或外部系统状态。
- **非内置插件工具名与风险自动升格**：
  - 从插件市场或本地目录安装的外部插件均标记为非内置包（`official = False`），宿主**只注册完整带前缀工具名** `plugin__<plugin-id>__<tool-name>`（不注册无前缀短名）；
  - 若非内置插件声明了 `network:outbound`、`network:outbound:<host|*>` 或 `network:private`，宿主在工具风险评估时会根据 `uses_network` 与 `side_effect` 将 `L0`/`L1` 工具自动升格为 **`L2`**（触发主会话安全审批），避免外网写操作绕过确认。

#### 1.4 最小权限对照表

宿主采用「能力即端口（Object-Capability）」模型：多数权限通过是否向 `PluginContext` 注入对应端口对象强制生效；出站网络权限由受管 `ctx.http` 执行，详见下表：

<details>
<summary><strong>展开查看权限与执行边界</strong></summary>

| 权限 | 执行方式 | 适用场景与限制 |
| --- | --- | --- |
| `secrets:own` | 端口强制（注入 `ctx.secrets` / `ctx.secret_vault`） | 访问独立 `0600` 凭证库与动态 Vault；`config_schema` 含任意 `"x-secret": true` 字段或需存储多实例密钥时必填。 |
| `storage:own` | 端口强制（注入 `ctx.data_dir`） | 读写插件专属数据目录（SQLite、本地缓存、同步游标）。 |
| `host:info` | 端口强制（注入 `ctx.host_info`） | 读取宿主元信息（端口、绑定地址、`AGENT_TOKEN` 强度等）。 |
| `http:webhook` | 路由挂载门禁 | 暴露 `POST /api/plugins/<plugin-id>/webhooks/<endpoint>`；需配套 `capabilities: ["webhooks"]` 与 `secrets:own`。 |
| `network:outbound` / `network:outbound:*` | `ctx.http` 公网门禁 + 工具风险升格 | 允许任意公网 HTTPS 主机，适用于确需由用户配置任意上游的插件。 |
| `network:outbound:<host>` / `network:outbound:*.<domain>` | `ctx.http` 公网门禁 + 工具风险升格 | 固定服务优先声明精确主机名（如 `network:outbound:api.day.app`）；子域通配符不匹配根域名。 |
| `network:loopback` | `ctx.http` 回环门禁，不单独触发工具风险升格 | 只允许 `localhost` / `127.0.0.1` / `[::1]` 的 HTTP(S)，解析结果必须是回环地址，且请求显式传 `allow_loopback=True`。 |
| `network:private` | `ctx.http` 私网门禁 + 工具风险升格 | 仅允许 HTTPS 到受支持私网地址（RFC 1918、Tailscale CGNAT、IPv6 ULA），且请求显式传 `allow_private=True`；不放行链路本地或云元数据地址。 |
| `events:subscribe:<pattern>` | 订阅校验门禁 | 订阅宿主领域事件（如 `events:subscribe:todo.due`、`events:subscribe:subtask.*`），`hooks` 中声明的事件必须被已授权模式覆盖。 |
| `process:spawn:<binary>` | 端口强制（`ctx.services` 白名单） | 通过看门狗启动受管外部进程（如 `cloudflared`、`tailscale`）；仅 `capabilities` 含 `"service"` 时允许。**禁止**与 `runtime_provider` 混用 `process:spawn:codex` / `process:spawn:codex.exe`。 |
| `runtime:provider` | 注册门禁（1.1.0+） | 注册动态模型执行器；声明 `capabilities: ["runtime_provider"]` 与顶层 `runtime_providers` 时必填，且 `min_pa_version ≥ 1.1.0`。 |
| `runtime:codex_profile` | 端口强制（注入 `ctx.codex_profiles`，1.1.0+） | 创建宿主托管的隔离 Codex CLI Profile；`runtime_providers.supports_codex_profile` 为 `true` 时必填。 |
| `runtime:invoke` | 端口强制（注入 `ctx.runtime`，1.2.0+） | 通过 `ctx.runtime.run_turn` / `resolve_route` 调用宿主模型执行引擎。 |
| `attention:publish` | 端口强制（注入 `ctx.attention`，1.2.0+） | 向主会话发布/更新/消解四级提醒与决策卡；须与 `capabilities: ["attention"]` 成对声明。 |

</details>

#### 1.5 公共 SDK 与受管出站 HTTP（1.3.0+）

- 从 `neko_plugin_sdk` 导入 `PluginBase`、`PluginContext`、`PluginHttpError` 等公共类型，不依赖宿主私有模块。`backend.plugins.sdk` 是宿主保留给历史插件的兼容入口，不用于新插件。`schema_version` 仍为 `"1.0"`。
- 至少声明一种网络权限才会注入 `ctx.http`，否则它为 `None`。受管端口校验目标域名和 DNS 解析结果，对连接使用已校验的 IP，并保留 TLS 证书校验。默认不跟随重定向、不使用环境代理或 `~/.netrc`；只有公网 HTTPS 可以在请求和宿主策略同时允许时使用环境代理。`python_inproc` 是可信进程内运行，端口门禁**不是** Python 沙箱，也不拦截旧插件自行打开的套接字。
- 普通请求用 `get` / `post` / `head` 或 `request`；WebDAV 和 SSE 可用 `stream`。按数据量设置 `max_response_bytes`，`timeout` 是覆盖读取响应体的整次请求时限。用 `async with` 关闭响应流，在同一任务中完成流上下文的进入与退出。由宿主在卸载时回收连接池，插件不应关闭共享端口。
- 用 `raise_for_status()` 检查 HTTP 状态，用 `PluginHttpError` 处理端口错误；不要把上游响应体、URL 凭证或请求头写入日志。CLI 查找和只读探测使用 `ctx.services.resolve_binary` / `probe`，二进制仍须由 `process:spawn:<binary>` 授权。

例如，声明 `min_pa_version: "1.3.0"` 和 `permissions: ["network:outbound:api.example.com"]` 后：

```python
from neko_plugin_sdk import PluginBase, PluginHttpError


class ExamplePlugin(PluginBase):
    async def request_status(self):
        try:
            response = await self.ctx.http.get(
                "https://api.example.com/status", timeout=5, max_response_bytes=65536
            )
            return response.raise_for_status().json()
        except (PluginHttpError, ValueError):
            return {"ok": False, "error": "状态服务不可用"}
```

---

### 2. 简洁配置页与状态面板契约（`config_schema` / `ui_slots` / `get_status_panel`）

配置页由宿主根据 `config_schema` 与 `ui_slots` 自动渲染，目标是**让普通用户在一屏内看懂并完成最小配置**：

- **只留主路径必填项**：默认展开区仅放当前模式的核心必填项；低频参数、调优项与运维开关通过 `"x-tier": "advanced"` 或 `"x-collapsed": true` 折叠。
- **按模式动态显隐**：多模式插件用 `enum` + `"x-enum-labels"`（可选 `"x-widget": "segmented"`），并通过 `"x-visible-when"` 与 `"x-required-when"` 联动专属字段。
- **动作按钮分层**：`ui_slots`（`settings.panel`）中仅保留 1–2 个高频动作为 `"tier": "primary"`（如「立即同步」「发送测试推送」），诊断、轮换密钥、导入等归为 `"tier": "secondary"` 并按模式过滤。
- **表单不塞长文档**：字段 `description` 限 1 句话；**禁止**在配置页或状态面板中堆砌操作教程、完整脚本源码或 `curl` 排错命令。

#### `config_schema` UI 扩展属性与控件渲染规则

- **受支持的扩展属性**：`x-secret`、`x-widget`、`x-group`、`x-tier`（`primary` / `advanced`）、`x-collapsed`、`x-placeholder`、`x-enum-labels`、`x-visible-when`、`x-required-when`。
- **控件渲染规则（与宿主前端实测一致）**：
  - `x-widget` 显式识别 `segmented`（分段切换）、`textarea`（多行文本）、`time`（时间输入）、`url`（URL 输入）；
  - **单选下拉**：声明了 `enum` 的字符串字段默认渲染为下拉选择框，在字段上用 `x-enum-labels` 为每个选项声明中文标签；
  - **多选复选框**：宿主根据 `type: "array"` 且包含 `items.enum` **自动渲染多选框**，在 `items` 上用 `x-enum-labels` 为每个选项声明中文标签，无需声明 `x-widget: "multiselect"`。
- **字段名与条件约束**：字段名不得以 `_configured` 结尾；所有条件表达式（`x-visible-when` / `x-required-when` / `match_config`）严禁引用 `x-secret` 字段。

#### `get_status_panel()` 状态面板与 `ActionResult.data.copy_items` 契约

- 当 `ui_slots` 包含 `{"slot": "settings.status_card", "renderer": "status_panel"}` 时，宿主前端状态卡会读取插件 `get_status_panel()` 返回字典中的以下约定字段：
  - `badge`（`{"text": "...", "tone": "ok"|"warn"|"danger"|"info"|"neutral"}`）：顶部状态徽章；
  - `phase`（字符串）：当前运行阶段标识；
  - `summary`（字符串）：一行状态摘要；
  - `access_url`（可选，`{url, label, show_qr, ephemeral}`）：对外 HTTPS 访问地址。**重要**：宿主优先通过 `get_remote_endpoints()` 采集 SDK 的 `RemoteEndpoint`，无有效结果时回退到状态面板的 `access_url`，将其纳入宿主手机扫码配对与远程访问地址列表（例如远程隧道插件）；
  - `alerts`（`[{tone, title?, text}]`）：异常提醒列表；
  - `checklist`（`[{label, ok, detail?}]`）：环境/安全自检项列表；
  - `logs`（字符串列表）：脱敏后的最近运行日志；
  - `setup_guide`（对象，可选）：结构化引导卡片。
- **一键复制卡（`copy_items`）**：`ui_slots` 动作处理函数返回的 `ActionResult(ok=True, message=..., data={"copy_items": [{"label": "...", "value": "..."}]})` 会被宿主配置页自动识别并弹出可一键复制的凭证/配置卡片（适合生成 Webhook Token 或一次性配置串；仅在主动触发动作时返回，勿写入持久状态面板）。

---

### 3. 事件订阅、通知通道、Webhook 与受管后台服务（`hooks` / `channel` / `webhooks` / `service`）

#### 3.1 领域事件与 `hooks` 契约

声明 `capabilities: ["hooks"]` 与匹配的 `events:subscribe:<pattern>` 权限后，宿主会为每个插件维护独立的 **`asyncio.Queue(maxsize=64)`** 异步派发事件（队列满时丢弃并记录日志，不阻塞宿主主流程）；支持在 `hooks[]` 中通过 `filter` 对象做精确键值过滤；Hook 连续异常计入 `FAILURE_LIMIT = 5` 熔断器。

**宿主 1.2.0 实际发射的 10 个领域事件清单**：

| 事件名 | 触发来源 | 典型场景 |
| --- | --- | --- |
| `todo.due` | 待办到期调度 | 待办提醒到达触发时间 |
| `echo.due` | 周期回响调度 | 周期性回响/提醒到期 |
| `briefing.morning` | 每日早报调度 | 早报生成完成并推送 |
| `briefing.weekly_ready` | 每周报告调度 | 周报生成就绪 |
| `dreaming.report_ready` | 夜间复盘调度 | Dreaming 复盘报告就绪 |
| `decision.required` | 主会话决策卡 / 续跑 | 需要用户拍板的决策卡生成 |
| `approval.required` | 安全审批 Broker | 高风险工具调用等待用户审批 |
| `subtask.completed` | 后台子任务引擎 | 后台子任务成功完成 |
| `subtask.failed` | 后台子任务引擎 | 后台子任务执行失败 |
| `subtask.stalled` | 后台子任务看门狗 | 后台子任务长时间停滞 |

#### 3.2 通知通道（`channel`）、Webhook（`webhooks`）与受管服务（`service`）

- **`channel`**：实现 `NotificationChannel`（`send` / `test_connection`），通过 `ctx.deliver_with_dedup(channel, message)` 借助宿主 `plugin_delivery_log` 表自动完成 **30 天去重**与 **180 秒并发租约**保护。
- **`webhooks`**：挂载于 `POST /api/plugins/<plugin-id>/webhooks/<endpoint>`；仅支持 `{"type": "bearer_secret", "secret_field": "<x-secret 字段>"}`（接受 `Authorization: Bearer` 或 `X-Plugin-Token`）；`max_body_bytes` 默认 `2 MiB` / 上限 `10 MiB`，`rate_limit_per_min` 默认 `60` / 上限 `600`；`handler` 名称禁止与保留方法（`on_load`、`on_unload`、`on_config_changed`、`invoke_tool`、`validate_config`、`get_status_panel`、`build_briefing_section`、`render_view`）冲突。
- **`service`**：搭配 `process:spawn:<binary>`，经 `ctx.services.spawn(binary, args, secret_env=..., binary_path=...)` 启动受管子进程；由宿主看门狗托管生命周期（宿主退出 EOF 自动清理），自动屏蔽代理环境变量与宿主 Token，密钥仅允许通过 `secret_env` 注入，**严禁**拼接进命令行 `args`。

---

### 4. 用户向教程（`docs/`）与开发者文档（`README.md`）分离

两类文档职责严格分离，禁止混写：

| 文档路径 | 读者 | 必须写什么 | 严禁写什么 |
| --- | --- | --- | --- |
| `plugins/<id>/docs/*.md` | **普通终端用户** | 1–3 分钟跑通的最短操作路径、按模式分主题的步骤（单步 ≤ 3 行）、脱敏截图、一句话排错 | 架构原理、Webhook 协议细节、大段源码、`curl` 联调命令 |
| `plugins/<id>/README.md` | **开发者 / 运维 / AI** | 模块职责、数据模型、Schema/Webhook 契约、联调方法、安全边界、二次开发说明 | 与 `docs/` 重复的新手点击截图教程 |

**硬性校验规则与配图限制条件**：
- **清单与体积**：`docs.entry` 与 `topics[].path` 须位于 `docs/`、`templates/` 或为 `README.md`（`.md` 结尾，单篇 ≤ **256 KiB**）；`topics` ≤ **12** 项，`quick_links` ≤ **8** 项（公开 `https://`）；善用 `match_config` 按所选模式只展示对应路径；长脚本/模板外置到 `templates/`。
- **严禁占位图上架**：禁止发布带「待替换 / TODO / 占位截图」字样的图片；截图未就绪时先不插图，待真实脱敏截图完成后随版本发布。
- **图片路径、格式与体积**：统一放 `docs/assets/`，使用**纯 ASCII、小写、无空格**文件名（如 `step-01-token.webp`）并按相对路径引用；仅允许 **PNG / JPEG / WebP** 且文件魔数与扩展名匹配（禁 SVG/GIF）；单图硬上限 **1 MiB**（推荐 WebP 200–400 KiB），单插件总图上限 **6 MiB**，必须遮盖真实 Token、邮箱与域名。

<details>
<summary><strong><code>docs</code> 清单声明示例</strong></summary>

```json
"docs": {
  "entry": "docs/guide.md",
  "title": "图文配置教程",
  "topics": [
    {
      "id": "quick_start",
      "title": "快速开始",
      "path": "docs/quick-start.md",
      "match_config": { "sync_mode": ["webdav"] }
    }
  ],
  "quick_links": [
    {
      "label": "官方控制台",
      "url": "https://example.com",
      "match_config": { "sync_mode": ["webdav"] }
    }
  ]
}
```

</details>

---

### 5. 插件自带 Skill（`bundled_skills`）

插件启用且配置就绪时，宿主以 `<plugin_id>:<slug>` 命名空间只读热加载随包 Skill 文件（领域提示词与分析流程），停用或卸载时自动移除（用户可在个人 `memory/skills/` 同名覆盖或在插件页按项关闭；插件代码严禁读写宿主 `memory/skills/`）。

- **清单硬性校验规则**：需声明 `capabilities: ["skills"]`；单插件 ≤ **4** 个；路径仅限一层 `skills/*.md`（禁路径穿越与软链），单文件 ≤ **16 KiB**；`slug` 匹配 `^[A-Za-z0-9_-]{1,64}$` 且插件内唯一；`priority` 为 `0–100`（默认 `50`）；`match_config` 禁引用 `x-secret` 字段。
- **文件头元数据格式**：Skill Markdown 首行应以 JSON HTML 注释声明索引元数据：
  ```markdown
  <!-- {"title": "每日领域教练", "trigger": "用户询问今日状态、趋势或异常时触发", "executor": "main"} -->
  ```
- **索引预算与轻量化保证**：宿主主会话的 Skill 索引总预算硬上限为 **`3200` 字符**（用户个人 Skill 保底 `1600` 字符，其余配额由各启用插件的 Skill 按 `priority` 轮询分配），因此 `title` 与 `trigger` 务必凝练精准。
- **计算与推理分离 & 工具发现**：确定性数值计算统一由 `tools` 输出；Skill 专注工具编排、缺数据降级、异常交叉验证与免责声明。由于外置插件工具实际注册名为 `plugin__<plugin-id>__<tool-name>`，Skill 中应引导模型先用 `search_tools` 检索并调用工具，避免写死易漂移的短名。

<details>
<summary><strong><code>bundled_skills</code> 清单声明示例</strong></summary>

```json
"capabilities": ["tools", "skills"],
"bundled_skills": [
  {
    "slug": "domain-daily-coach",
    "path": "skills/domain-daily-coach.md",
    "priority": 60,
    "match_config": {}
  }
]
```

</details>

---

### 6. 双模式可视化看板与按项实时渲染（`views`）

插件最多声明 **8** 个视图（需 `capabilities: ["views"]` 并实现 `render_view(self, view_id, params, ctx: ViewRenderContext) -> ViewPayload | dict | None`）。清单 `surfaces` 支持 `chat_card`、`briefing_drawer`、`plugin_preview`（以及预留的 `briefing_card`，当前简报卡片仅展示 `BriefingSection` 摘要并通过 `detail_view` 打开 `briefing_drawer` 抽屉）。

- **按项实时渲染控制**：通过 `enabled_by_default`、`default_live_render` 与 `quick_entry`（建议只给 1 个高频主看板开启）设定默认体验；用户可在插件页**按视图独立开关**启用状态、实时渲染与快捷入口。当 `live_render=false` 时，主会话仅显示轻量占位卡，点击后再渲染。
- **工具返回联动（`_ui_view`）**：工具返回字典可附带 `"_ui_view": {"view_id": "...", "params": {...}}`，宿主自动剥离并生成持久化 `ui_cards`（单条消息上限 **2** 张），**不会把看板 HTML 灌入 LLM 上下文**；普通数据字段仍须保持精简结构化，严禁塞入 HTML。

#### Mode A：`declarative`（首选，原生 6 种组件，单视图 ≤ 12 个）

自动适配宿主多套浅/深配色主题、桌面/移动端且无 XSS 风险，合法 `tone` 为 `ok` / `warn` / `danger` / `info` / `neutral`：

| 组件 `type` | 跨领域适用场景 | 核心字段 |
| --- | --- | --- |
| `kpi_grid` | 恢复度/步数、收益率/回撤、本月收支、可用率 | `items: [{label, value, unit?, delta?, tone?, sparkline?}]`, `columns?` (1–4) |
| `bar_line_chart` | 睡眠+HRV、收益+基准、收支对比、QPS+延迟 | `labels`, `series: [{name, kind: "bar"\|"line"\|"area", values, unit?, tone?}]`, `reference_band?` |
| `stacked_bar` | 睡眠四分期、资产配置、支出分类、资源占比 | `segments: [{label, value, tone?, display?}]` 或多行 `rows` |
| `heatmap_calendar` | 运动强度、交易盈亏、阅读时长、故障分布 | `cells: [{date, value, level? (0–4), note?}]`, `unit?` |
| `alert_list` | 生理异常、风控预警、预算超支、节点告警 | `items: [{tone?, title?, text, suggestion?}]` |
| `data_table` | 训练明细、持仓列表、大额账单、慢接口排行 | `columns: [{key, label, align?}]`, `rows`, `empty_text?` |

#### Mode B：`sandbox_html`（自定义离线视图备选方案与 CSP 安全约束）

仅在原生 6 种组件无法表达特定图表（如睡眠甘特图、K 线叠加、桑基/拓扑图）时使用，受宿主与前端双重校验：

- **仅输出正文片段**：可含 HTML/SVG 及内联 `<style>`/`<script>`，**严禁** `<meta>`、`<base>`、`<iframe>`、`<frame>`、`frameset`、`<object>`、`<embed>`、`<applet>`、`<link>`（共 9 类禁用标签）；UTF-8 体积硬上限 **256 KiB**（推荐 ≤ 32 KiB）。
- **严格离线零外链**：运行于 `sandbox="allow-scripts"`（无 `allow-same-origin`）与严格 CSP（`default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; font-src data:; connect-src 'none'; form-action 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'`），禁止外链资源与 `fetch`/`XHR`。
- **强制主题变量与无闪烁换肤**：配色必须使用 `--neko-bg` / `--neko-surface` / `--neko-elevated` / `--neko-text` / `--neko-text-muted` / `--neko-border` / `--neko-accent` / `--neko-ok` / `--neko-warn` / `--neko-danger` / `--neko-chart-1..6`，严禁写死纯黑/纯白底色；宿主壳层自动监听主题与配色方案变更并通过 `neko:theme` 实时推送（无需重载 iframe），自动同步高度（`neko:resize`），并提供 `window.nekoView.requestParams(params)` 与 `window.nekoView.askChat(prompt)`。
- **降级必填**：两种模式均须返回可读的 `fallback_markdown`；无数据时返回 `status="empty"`，禁止抛异常。

<details>
<summary><strong><code>views</code> 清单声明与工具 <code>_ui_view</code> 返回示例</strong></summary>

```json
"capabilities": ["tools", "views"],
"views": [
  {
    "id": "overview_dashboard",
    "title": "领域概览看板",
    "description": "核心 KPI、趋势图与异常提醒。",
    "mode": "declarative",
    "quick_entry": {
      "enabled": true,
      "label": "概览看板",
      "icon": "bar-chart-3",
      "default_params": { "days": 7 }
    },
    "default_live_render": true,
    "enabled_by_default": true,
    "default_params": { "days": 7 },
    "params_schema": {
      "type": "object",
      "properties": {
        "date": { "type": "string", "pattern": "^\\d{4}-\\d{2}-\\d{2}$" },
        "days": { "type": "integer", "minimum": 1, "maximum": 30 }
      },
      "additionalProperties": false
    },
    "surfaces": ["chat_card", "briefing_drawer", "plugin_preview"]
  }
]
```

```python
return {
    "ok": True,
    **structured_data,
    "_ui_view": {
        "view_id": "overview_dashboard",
        "params": {"date": end_date, "days": days},
    },
}
```

</details>

---

### 7. 聚合展示：每日/每周简报与历史回看（`briefing`）

声明 `capabilities: ["briefing"]`、顶层 `briefing.daily` / `briefing.weekly`（推荐嵌套写法；旧版顶层 `supports_daily` 仍兼容）并实现 `async def build_briefing_section(self, request: BriefingRequest) -> BriefingSection | None` 即可接入宿主简报中心：

- **清单字段约束**：`target_offset_days`（仅 `daily`）为 `-30` 至 `0` 的整数（默认 `-1`）；`priority` 为 `0–100`（越小越靠前）；`supports_history` 声明是否支持历史日期/历史周回看。
- **返回结构（`BriefingSection`）**：包含 `section_id`、`title`、`subtitle`、`status`（`ok`/`empty`/`stale`/`error`）、`badge`、`summary`、`metrics`（≤ **4** 项）、`highlights`（≤ **3** 条）、`alerts`（≤ **3** 条）、`sparkline`（≤ **31** 点）、`detail_view`（`{"view_id", "params", "label"}`）、`ask_prompt` 与 `data_as_of`。
- **声明式展示**：简报图标由清单 `icon` 指定（支持 `activity`、`folder-git-2`、`heart-pulse`、`puzzle`）；有趋势时由提供者返回 `sparkline: {"label": "每日耗时", "values": [1, 2], "unit": "小时"}`，无可用趋势时省略。
- **只查本地快读（≤ 3.0 秒）**：宿主对单插件采集施加 `BRIEFING_TIMEOUT = 3.0s` 超时隔离；仅读取插件本地库或轻量缓存，**严禁在简报构建中阻塞发起慢速外网同步**。
- **空数据降级与详情抽屉**：目标日/周无数据时返回 `status="empty"` 或 `None`，严禁抛未捕获异常；非连续数据源若回退至最近有效日，须在 `subtitle` 与 `data_as_of` 如实标注；复杂图表通过 `detail_view` 打开 `briefing_drawer` 详情抽屉。
- **1.2.0 聚合现状与 `attention(level="digest")` 边界**：
  - `briefing` 属于**按需拉取（Pull）**的周期指标卡片，结果缓存于 `plugin_briefing_sections` 表；
  - `attention(level="digest")` 属于插件主动**推送（Push）**的待汇总动态，适合不按固定日历切分的事件型摘要；
  - 在 1.2.0 中，插件简报区块仅作为结构化 UI 卡片展示在日报/周报页面中，尚未进入宿主夜间 Dreaming 复盘或周报核心文本的 LLM 语义综合（主会话与复盘上下文均保持零插件膨胀）。

<details>
<summary><strong><code>briefing</code> 清单声明示例</strong></summary>

```json
"capabilities": ["tools", "briefing"],
"briefing": {
  "daily": {
    "enabled_by_default": true,
    "title": "昨日领域总结",
    "icon": "activity",
    "target_offset_days": -1,
    "supports_history": true,
    "priority": 30
  },
  "weekly": {
    "enabled_by_default": true,
    "title": "每周趋势复盘",
    "icon": "activity",
    "supports_history": true,
    "priority": 30
  }
}
```

</details>

---

### 8. 动态模型执行器（`runtime_provider` / `runtime_providers`，1.1.0+）

自 **Neko 1.1.0** 起，插件可通过 `runtime_provider` 能力向宿主注册一个或多个模型执行器（参考官方实现 `plugins/neko-plugin-custom-providers/`），按声明的能力标签统一接入主聊模型选择器与后台子任务路由：

- **清单声明与权限校验**：
  - 声明 `capabilities` 包含 `"runtime_provider"`、`permissions` 包含 `"runtime:provider"` 且 `min_pa_version >= "1.1.0"`。
  - 顶层 `runtime_providers` 对象仅允许 `mode`（`"static"` 或 `"dynamic"`，默认 `"dynamic"`）、`max_instances`（整数 `1–32`，默认 `16`）和 `supports_codex_profile`（布尔，默认 `false`）。
  - 若 `supports_codex_profile` 为 `true`，必须同时申请 `"runtime:codex_profile"` 权限；**严禁**申请 `process:spawn:codex` 或 `process:spawn:codex.exe` 绕过宿主托管适配器。
- **SDK 接口与上下文注入**：
  - 实现 `async def get_runtime_providers(self) -> Sequence[RuntimeProvider]`。
  - 每个实例实现 `RuntimeProvider` 协议：`descriptor() -> ProviderDescriptor`、`async def health_check() -> ProviderHealth`、`async def list_models() -> Sequence[ModelDescriptor]`、`create_runner() -> RuntimeAdapter`（标准 HTTP 协议可用 `FunctionRuntimeAdapter` 封装）与 `async def aclose() -> None`。
  - 宿主通过 `PluginContext` 注入：`ctx.secret_vault`（`PluginSecretVault`，需 `secrets:own`）、`ctx.codex_profiles`（`CodexProfileFactory`，需 `runtime:codex_profile`）、`ctx.notify_providers_changed()` 与 `ctx.refresh_runtime_provider(provider_id)`。
- **运行时校验与能力路由**：
  - 导出实例总数不得超过 `runtime_providers.max_instances`；`provider_id` 须匹配 `^[a-z][a-z0-9_-]{1,39}$`（2–40 字符），且不得与宿主内置 ID（`auto`、`local`、`agy`、`codex`、`claude`、`dsh`、`deepseek`、`ollama`）或其他已注册执行器冲突。
  - `ProviderDescriptor.badge_color` 若非空，必须匹配 `^#[0-9a-fA-F]{6}$`。
  - 通过 `ProviderCapabilities` 准确声明 `execution_kind`（`"api"` / `"codex_profile"`）、`supports_main_chat`、`supports_subtasks`、`supports_streaming`、`supports_tools`、`supports_vision`、`supports_native_tools`、`supports_reasoning_effort`、`supports_session_resume` 与 `supports_web_search`。
- **凭证隔离与 Codex Profile 安全约束**：
  - **严禁**在 JSON 配置草稿、服务 URL、`custom_headers` 或工具参数中保存/传入明文凭证；多实例动态密钥统一写入 `ctx.secret_vault`（独立 `0600` 存储并接入宿主全局脱敏），配置中仅保留 `secret_name` 引用。
  - 独立 Codex Profile 必须通过 `ctx.codex_profiles.create_adapter(CodexProfileSpec(...))` 创建，仅传递结构化参数与 `secret_name` 引用，禁止传入原始 CLI 参数、任意环境变量或明文密钥；删除实例时须调用 `cleanup_profile(profile_id)` 清理隔离目录。
  - 本地 HTTP 仅限显式放行后的回环地址（`localhost`、`127.0.0.1`、`[::1]`），非回环地址强制使用 HTTPS。

<details>
<summary><strong><code>runtime_providers</code> 清单声明示例</strong></summary>

```json
"min_pa_version": "1.3.0",
"capabilities": ["runtime_provider", "tools", "ui_slots", "views"],
"permissions": [
  "runtime:provider",
  "runtime:codex_profile",
  "network:outbound:*",
  "storage:own",
  "secrets:own"
],
"runtime_providers": {
  "mode": "dynamic",
  "max_instances": 16,
  "supports_codex_profile": true
}
```

</details>

---

### 9. 独立工作台、插件 API、主会话提醒与宿主运行时（1.2.0+）

自 **Neko 1.2.0** 起，面向深度交互型插件（如多项目研发工作台 `neko-plugin-dev-projects`），宿主提供四项协同能力，全部要求 `min_pa_version >= "1.2.0"`。

#### 9.1 独立前端工作台（`ui_slots` / `workspace.nav`）

- **清单声明与硬校验**：在 `ui_slots` 中添加 `"slot": "workspace.nav"` 项：
  - 必填字段：`id`、`label`、`route_hash`（必须匹配 `^#[a-z][a-z0-9-]{1,31}$`，且**禁止**使用宿主保留路由 `#plugins` 与 `#wiki`）；
  - 可选字段：`icon`（Lucide 图标名）、`order`（导航排序权重）、`entry`（打包后 ESM 入口，必须位于 `ui/*.js`）、`style`（可选样式文件，必须位于 `ui/*.css`）；
  - 体积与路径限制：`ui/*.js` 与 `ui/*.css` 单文件均 ≤ **`512 KiB`**，禁止路径穿越或隐藏路径段；未编译的 TSX/CSS 源码放在 `ui_src/`，由 `scripts/build_registry.py` 自动排除在发布归档之外。
- **前端入口与宿主注入契约**：
  - 宿主前端拉取 `ui/*.js` 与 `ui/*.css`，动态导入模块并调用命名导出 `export function createWorkbench(hostSdk: WorkbenchHostSdk): ComponentType<WorkbenchProps>`；
  - **`WorkbenchHostSdk`**：宿主冻结注入 `{ React, jsxRuntime, ui }`，其中 `ui` 包含宿主共用基础组件（`CatThinking`、`QuoteBlock`、`QuoteButton`、`ToolChips`、`DecisionCard`、`cleanStreamingDecisionText`、`Markdown`、`ModalDialog`、`DialogClose`、`SheetHandle`、`dismissDialog`）；构建时可将 `react`、`react/jsx-runtime` 外置至 `hostSdk` 以避免重复打包 React。
  - **`WorkbenchProps`**：宿主向渲染组件传入 `{ api, subscribeEvents, routeHash, hash, writeHash }`，用于发起带宿主鉴权的请求、订阅实时 SSE 事件及同步 URL Hash 子路由。
- **主题联动与安全警示**：
  - 工作台 CSS 以 `<style data-plugin-workbench="<plugin_id>:<nav_id>">` 挂载到宿主文档，与宿主浅/深色及多套配色方案（`data-resolved-theme`、`data-palette`）共享 CSS 变量，请务必为样式加上专属前缀作用域避免污染主界面；
  - **同源安全边界**：`workspace.nav` 脚本运行在宿主同源页面上下文中（不同于 `sandbox_html` 的异源 iframe 隔离），仅适用于高度可信的工作台插件；严禁在工作台脚本中读取或外传宿主凭证。

#### 9.2 插件 HTTP API（`api`）

- 声明 `capabilities: ["api"]`，在 `PluginBase` 子类中实现 `def get_api_router(self) -> APIRouter | None` 返回 FastAPI `APIRouter`。
- 宿主统一将其挂载到 `/api/plugins/<plugin-id>/api` 与 `/api/plugins/<plugin-id>/api/{subpath:path}`，自动继承宿主鉴权与插件启停状态校验。
- 宿主会对文本与 JSON 响应启用 `ManagedStream` 流式凭证脱敏；返回文本/JSON 时请显式声明标准 `Content-Type`（如 `application/json`、`text/plain`、`text/event-stream`），确保脱敏过滤器准确生效。

#### 9.3 主会话提醒与跨端决策卡（`attention`）

- 必须成对声明 `capabilities: ["attention"]` 与 `permissions: ["attention:publish"]`，宿主才会注入 `ctx.attention`（`AttentionInbox`）。
- **发布与更新（`ctx.attention.upsert`）**：
  ```python
  ctx.attention.upsert(
      item_key,
      revision=1,                # 严格递增正整数（乐观锁，旧版本写入自动忽略）
      level="decision",          # "badge" | "digest" | "followup" | "decision"
      title="标题",
      summary="简明说明",
      deep_link="#projects/...", # 可选：点击跳转回工作台子路由
      origin_message_id=None,    # 可选：关联触发它的主会话消息 ID
      decision={...},            # level="decision" 时的选项卡片定义
      facts={...},               # 可选：轻量结构化展示事实
  )
  ```
  不再需要关注时调用 `ctx.attention.resolve(item_key, ...)` 消解。
- **四级提醒语义差异**：
  - `badge`：仅更新侧栏未读计数/角标，不打扰主会话；
  - `digest`：汇入简报/摘要动态，不产生独立主会话消息；
  - `followup`：经 **1.5 秒批合并**后向主会话写入一条 `<plugin_attention>` 系统展示卡，**永不自动触发主聊 LLM 推理**（守住轻量与费用底线）；
  - `decision`：在主会话生成标准跨端决策卡（附 `attention_source` 与 `revision` 乐观锁），用户点击选项后宿主回调插件方法：
    ```python
    async def resolve_attention_decision(
        self, item_key, *, option_id, resolution_text, mode, expected_revision
    ):
        ...
    ```
    插件须校验 `expected_revision`、卡片当前状态与 `option_id` 合法性，保证幂等与并发安全。

#### 9.4 宿主运行时调用（`runtime:invoke`）与实时 SSE 推送

- **`ctx.runtime`（需 `runtime:invoke` 权限）**：
  - `await ctx.runtime.run_turn(...)`：复用宿主模型执行管线运行受控回合/子任务；
  - `ctx.runtime.resolve_route(task_mode, provider=None, model=None, effort=None, fallback=("codex", "default"))`：按用户偏好与任务类型解析最终 `provider` / `model` / `effort`。
- **实时推向前端的 3 类 SSE 事件**：
  - `ctx.publish_event(event, payload, droppable=False)` → 推送 SSE `type: "plugin_event"`（自动脱敏；高频流式增量建议设 `droppable=True`，在队列积压 ≥ 200 时自动丢弃保流）；
  - `ctx.set_nav_badge(count=0, label="", tone="attention")` → 推送 SSE `type: "plugin_nav"`（实时更新侧栏工作台角标，`tone` 可选 `"default"` / `"attention"` / `"active"`）；
  - `ctx.notify_state_changed()` → 推送 SSE `type: "plugins"`（触发前端刷新插件列表与状态卡）。

<details>
<summary><strong>1.2.0 工作台 + API + Attention 清单声明示例</strong></summary>

```json
"min_pa_version": "1.3.0",
"capabilities": ["api", "attention", "ui_slots", "tools", "skills", "briefing"],
"permissions": ["storage:own", "runtime:invoke", "attention:publish"],
"ui_slots": [
  {
    "slot": "workspace.nav",
    "id": "projects",
    "label": "项目",
    "icon": "folder-git-2",
    "order": 20,
    "route_hash": "#projects",
    "entry": "ui/workbench.js",
    "style": "ui/workbench.css"
  }
]
```

</details>

---

## 本地调试、测试与发布流程

### 1. 本地调试与安装源
- 在隔离测试宿主的 **「插件 → 安装外部插件 → 本地目录」** 中填入 `<path-to-neko-plugins>/plugins/<plugin-id>`。
- 若已执行 `npm ci`，请用单个插件目录或 `registry.json` 安装，不要把包含 `node_modules/` 的仓库根目录用作本地安装源。
- 宿主拒绝符号链接作为安装源或出现在包内；若路径包含软链，请先解析真实路径：
  ```bash
  realpath <path-to-neko-plugins>/plugins/<plugin-id>
  ```

### 2. 静态检查与集成测试
测试套件全部在临时目录、临时数据库和模拟 CLI 中执行，不污染本机数据：

```bash
# 指向已安装 Python 和前端依赖的 Neko 1.4.0+ 宿主仓库
export PA_HOST=/path/to/neko-agent

# 从插件仓锁文件安装构建依赖；构建不依赖宿主前端
npm ci
npm run build:ui
# UI 测试还会加载 PA_HOST 的共享组件；同命令运行桌面 stdio 测试
npm run test:ui

# 校验打包产物与 registry.json 一致性
"$PA_HOST/.venv/bin/python" scripts/build_registry.py --check

# 代码规范与导入顺序检查
"$PA_HOST/.venv/bin/ruff" check plugins scripts tests

# 运行全部插件集成与契约测试
"$PA_HOST/.venv/bin/python" -m pytest -q
```

### 3. 打包与发布流程（每次改插件必做）

Neko 运行的是安装时复制到宿主目录的独立快照，仅修改工作区源码不会自动生效。每次更新插件后请按顺序完成以下 4 步：

1. **递增版本**：更新 `plugins/<plugin-id>/plugin.json` 中的 `version`（SemVer）。
2. **重建归档与索引**：生成新的 `dist/<plugin-id>-<version>.tar.gz` 并刷新 `registry.json`（含版本号、下载地址与 SHA-256；脚本会自动排除 `ui_src/`、`node_modules/`、`__pycache__/` 与隐藏目录，并按源码文件可执行位保留 `0755`/`0644` 权限）：
   ```bash
   python3 scripts/build_registry.py
   python3 scripts/build_registry.py --check
   ```
3. **跑通检查**：执行 `ruff check` 与 `pytest -q` 确认无回归。
4. **宿主端核验**：提交推送后，在 Neko 插件详情页点击 **「检查并更新」**（或重装），核对版本号与代码指纹，实测配置页、Skill、看板、工作台与简报展示正常。

---

## 贡献新插件

欢迎提交 Pull Request 贡献各领域插件，提交前请核对：

- [ ] 插件位于 `plugins/<plugin-id>/`，目录名与 `plugin.json` 的 `id` 一致，包含 `LICENSE` 与开发者向 `README.md`；
- [ ] 使用 `neko_plugin_sdk` 的插件声明 `min_pa_version ≥ 1.3.0`，不导入 `backend.*`；出站请求走 `ctx.http`，按目标配置最小网络权限；
- [ ] 遵循最小权限原则，工具均为 `"exposure": "secondary"`、全名 ≤ 64 字符，并准确声明 `risk_level` / `uses_network` / `side_effect`；
- [ ] 配置页仅保留主路径必填项，高级选项已折叠，多选字段使用 `type: "array"` + `items.enum`，未在表单塞入长教程或源码；
- [ ] 如含 `docs/` 教程，已与 `README.md` 职责分离、无占位截图，图片位于 `docs/assets/` 且满足 ASCII 命名与体积限制；
- [ ] 如含 `bundled_skills`，位于 `skills/*.md`（≤ 16 KiB，≤ 4 个，首行含 JSON 元数据注释），计算与推理分离并含免责声明；
- [ ] 如含 `views`，首选 `declarative` 6 种组件；`sandbox_html` 满足严格离线零外链、无 9 类禁用标签、`--neko-*` 主题变量、≤ 256 KiB 且提供 `fallback_markdown`；
- [ ] 如含 `briefing`，只读本地快读（≤ 3.0 秒）不阻塞外网同步，并覆盖有数据、空数据、历史日期与周报边界测试；
- [ ] 如含 `runtime_provider`，`min_pa_version ≥ 1.1.0`，已声明 `runtime:provider`（含 Codex Profile 时加 `runtime:codex_profile` 且禁 `process:spawn:codex`），动态凭证仅存 `ctx.secret_vault`；
- [ ] 如含 1.2.0 工作台/API/提醒（`workspace.nav` / `api` / `attention`），`min_pa_version ≥ 1.2.0`，路由合规且前端编译产物 `ui/*` ≤ 512 KiB（源码放 `ui_src/`），`attention` 与 `attention:publish` 成对声明并校验 `revision`；
- [ ] 已运行 `python3 scripts/build_registry.py`（及 `--check`）同步更新 `dist/` 与 `registry.json`，并通过 `ruff` 与 `pytest`。

## 许可证

本仓库采用 [MIT 协议](LICENSE)。
