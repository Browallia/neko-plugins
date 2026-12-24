# Neko Plugins

[![Registry Schema](https://img.shields.io/badge/registry-1.0-blue)](registry.json)
[![Neko Host](https://img.shields.io/badge/Neko-1.2.0-brightgreen)](https://github.com/Browallia/neko-agent)
[![License: MIT](https://img.shields.io/badge/license-MIT-informational)](LICENSE)

**[Neko](https://github.com/Browallia/neko-agent) 官方开源插件市场与 1.2.0 插件开发规范仓库。**

本仓库统一维护官方可独立安装的插件源码、可复现打包归档（`dist/`）、宿主可读发布索引（`registry.json`）以及面向开发者和 AI 编程助手的插件开发标准。

Neko 插件平台不对具体业务领域做硬编码，除工具、渠道、事件 Hook、Webhook 与受管后台服务外，还支持四类扩展能力：

- **动态模型执行器（`runtime_provider` / `runtime_providers`，1.1.0+）**：由插件动态注册自定义模型执行器（如 OpenAI / Anthropic 兼容中转站、本地模型网关或宿主托管的独立 Codex Profile），按能力声明接入主聊与后台子任务路由；
- **插件自带 Skill（`bundled_skills`，0.9.0+）**：随插件热加载领域提示词与分析流程，卸载时自动移除；
- **双模式可视化看板（`views`，0.9.0+）**：支持原生 6 种声明式组件与严格离线 CSP 沙箱 HTML，统一复用于主会话卡片、简报详情抽屉、快捷入口与配置页预览；
- **周期简报与历史回看（`briefing`，0.9.0+）**：接入宿主统一每日简报、每周报告与任意历史日期回看。

1.2.0 的工作台契约还支持以下能力；Dev Projects 须等包含该契约的宿主版本发布后再上架。

- `api` 通过 `get_api_router()` 提供路由，统一挂载到 `/api/plugins/<plugin-id>/api`，沿用宿主鉴权。
- `attention` 通过 `ctx.attention` 发布待办和决策卡。处理决策时校验版本、卡片状态与选项 ID。
- `ui_slots` 中的 `workspace.nav` 声明导航、路由和打包后的脚本、样式。工作台脚本拥有宿主同源权限，安装前请核对来源和指纹。

无论你想接入**自定义模型网关、苹果健康、股票/投资持仓、个人记账、阅读笔记、通知推送、内网穿透还是服务器监控**，都可以按同一套契约快速构建并分发插件。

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

> **安全与启用提示**：安装后请在插件详情页核对 **SHA-256 代码指纹** 与 **权限清单**，确认无误再启用。宿主会复制一份独立快照到自身安装目录并拒绝符号链接；若某插件与宿主内置渠道共用相同 `id`（如 `neko-plugin-bark`），请先在隔离实例中验证后再替换。

---

## 官方插件清单

当前仓库适配 **Neko 1.2.0** 宿主契约（各插件实际最低宿主版本见下表，全部遵循 MIT 协议）：

| 插件 | 最新版本 | 最低宿主版本 | 核心能力 | 亮点与适用场景 |
| --- | --- | --- | --- | --- |
| [**研发项目与桌面伴侣**](plugins/neko-plugin-dev-projects/README.md)<br>`neko-plugin-dev-projects` | `1.0.1` | `1.2.0` | `api` `attention` `ui_slots` `tools` `skills` `briefing` | 为多项目研发提供独立「项目」工作台、Squad V2 协作槽位与 Git Worktree 安全合流，联动主会话跨端决策卡，并支持桌面原生选模、成员会话自动收口与 MCP 桥。 |
| [**苹果健康与健身记录**](plugins/neko-plugin-apple-health/README.md)<br>`neko-plugin-apple-health` | `0.5.1` | `0.9.0` | `webhooks` `tools` `hooks` `ui_slots` `skills` `views` `briefing` | 本地同步苹果健康与体能训练（支持 Health Auto Export 坚果云 WebDAV、直连 Webhook 推送与历史归档导入），自带日常/周度健康分析 Skill、声明式概览看板 + 离线睡眠节律看板，以及每日/每周健康简报。 |
| [**Bark iOS 推送**](plugins/neko-plugin-bark/README.md)<br>`neko-plugin-bark` | `0.1.3` | `0.5.0` | `channel` `hooks` `tools` `ui_slots` | 通过 Bark 向 iPhone/iPad 发送 iOS 原生系统提醒，支持待办、复盘、子任务状态、选择确认与安全审批分类推送。 |
| [**自定义模型与代理（Custom Providers）**](plugins/neko-plugin-custom-providers/README.md)<br>`neko-plugin-custom-providers` | `0.1.1` | `1.1.0` | `runtime_provider` `tools` `ui_slots` `views` | 接入 OpenAI / Anthropic 兼容中转站、本地模型网关及宿主托管的独立 Codex Profile（最多 16 个动态实例），通过插件 Vault 隔离管理凭证，供主聊与后台子任务选择及模型发现。 |
| [**家庭主机远程连接**](plugins/neko-plugin-tunnel/README.md)<br>`neko-plugin-tunnel` | `0.1.0` | `0.6.0` | `service` `tools` `ui_slots` | 零服务器成本的家庭主机远程 HTTPS 隧道（支持 Cloudflare Tunnel 与 Tailscale Serve），提供一键启停、安全自检与手机扫码连接。 |

---

## 1 分钟用 AI Agent 开发你的专属插件

Neko 插件契约完全声明式、可静态校验。你可以把下面这段 Prompt 直接复制给 **Claude Code、Codex、Cursor** 等 AI 编程助手，替换最上方「我的插件需求」后，即可自动生成符合 **Neko 1.2.0** 规范的完整插件脚手架、用户图文教程与集成测试。

> 建议在已签出本仓库的目录中运行，并将 `PA_HOST` 指向本地 [Neko](https://github.com/Browallia/neko-agent) 源码仓库以便 Agent 直接跑通校验与单测。

```markdown
请在本仓库（Browallia/neko-plugins）中，严格按照根目录 README.md 的「Neko 1.2.0 插件开发规范」，为我新建一个可直接发布的 Neko 插件。

### 我的插件需求
- 插件 ID：neko-plugin-<你的领域短名，如 portfolio / ledger / reading / provider>
- 插件名称：<中文名称>
- 核心场景：<用 2-4 句话说明数据源或模型接口、同步/查询方式、想在对话中问什么、看板要展示什么、每日/每周简报要总结什么>

### 必须落实的工程与规范要求
1. **目录与清单（`plugins/<plugin-id>/`）**：
   - 生成 `plugin.json`（`schema_version: "1.0"`，按所选能力设置 `min_pa_version`，使用 `runtime_provider` 至少为 `"1.1.0"`，使用工作台契约至少为 `"1.2.0"`）、`plugin.py`（继承 `backend.plugins.sdk.PluginBase`）、`LICENSE`（MIT）和开发者向 `README.md`。
   - 遵循最小权限原则：按需声明 `secrets:own`、`storage:own`、`network:outbound:<host>`、`runtime:provider`、`runtime:codex_profile` 等权限；所有工具均为 `"exposure": "secondary"`，全名 `plugin__<plugin-id>__<tool-name>` ≤ 64 字符，只读查询优先标 `L0`。
2. **简洁配置页**：
   - 默认展开区只放主路径必填字段，低频项放入 `"x-tier": "advanced"` 或 `"x-collapsed": true`；多模式场景用 `x-visible-when` / `x-required-when` 动态显隐；动作按钮分 `primary` / `secondary`，禁止把长教程或大段代码塞进表单描述。
3. **文档严格分离（用户向 `docs/` vs 开发者向 `README.md`）**：
   - 在 `docs/` 下编写面向普通用户的最短上手教程（每步 ≤ 3 行，按模式分 `topics` 与 `match_config`），并在 `plugin.json` 中声明 `docs`。
   - 严禁生成或引用占位截图；图片未就绪时先留纯文字清晰步骤。
4. **插件自带 Skill（`bundled_skills`，按需）**：
   - 在 `skills/` 下提供 1–2 个 Skill 文件（领域提示词与分析流程，`.md`，单文件 ≤ 16 KiB），做到确定性计算由 `tools` 输出、Skill 只负责工具编排、缺数据降级、异常交叉验证与免责声明。
5. **双模式看板（`views`，按需）与按项实时渲染**：
   - 优先实现至少 1 个 `mode: "declarative"` 主看板（复用 6 种标准组件，开启 `quick_entry` 与 `default_live_render: true`）；如需自定义复杂图表再增加 `sandbox_html` 视图（严格离线零外链、无禁用标签、全部使用 `--neko-*` CSS 变量、≤ 256 KiB、提供 `fallback_markdown`）。
   - 核心分析工具返回结构化数据时附带 `_ui_view` 引用，不把 HTML 写入普通数据字段。
6. **每日/每周简报与历史回看（`briefing`，按需）**：
   - 实现 `build_briefing_section`，支持 `daily` / `weekly` 及 `supports_history: true`，只读本地存储（≤ 3 秒），妥善处理有数据、空数据与历史日期场景，并附 `detail_view` 与 `ask_prompt`。
7. **动态模型执行器（`runtime_provider`，按需，1.1.0+）**：
   - 若注册自定义模型执行器，声明 `capabilities: ["runtime_provider"]`、`permissions: ["runtime:provider", "secrets:own"]` 与顶层 `runtime_providers`（需独立 Codex Profile 时增加 `supports_codex_profile: true` 与 `"runtime:codex_profile"`，严禁申请 `process:spawn:codex`）。
   - 实现 `get_runtime_providers()`，动态密钥仅存入 `ctx.secret_vault` 并通过 `secret_name` 引用，禁止在配置、URL、请求头或工具参数中出现明文凭证。
8. **验证与打包流程**：
   - 在 `tests/` 下编写集成测试，覆盖清单校验、核心工具、配置校验及已启用的 `views` / `briefing` / `runtime_provider` 契约边界；
   - 运行 `python3 scripts/build_registry.py` 更新 `dist/` 与 `registry.json`；
   - 运行 `ruff check plugins scripts tests` 与 `pytest -q` 直至全部通过，并汇报改动文件与验证结果。
```

---

## 仓库目录结构

```text
neko-plugins/
├── plugins/
│   └── <plugin-id>/            # 目录名必须与 plugin.json 的 id 完全一致
│       ├── plugin.json         # 插件清单（契约与权限声明）
│       ├── plugin.py           # 入口模块（继承 backend.plugins.sdk.PluginBase）
│       ├── LICENSE             # 独立许可证
│       ├── README.md           # 开发者向文档（架构、契约、联调、二次开发）
│       ├── skills/             # 可选：插件自带 Skill（*.md，需声明 capabilities: ["skills"]）
│       └── docs/               # 推荐：用户向简洁图文教程
│           ├── guide.md        # 入口文档（按 plugin.json docs.entry 指向）
│           └── assets/         # 真实脱敏截图（PNG / JPEG / WebP）
├── dist/                       # scripts/build_registry.py 生成的可复现 tar.gz 归档
├── registry.json               # 宿主可读插件索引（版本、下载地址、SHA-256）
├── scripts/build_registry.py   # 确定性打包与索引生成脚本
├── tests/                      # 基于宿主 PluginManager 的集成与契约测试
└── pyproject.toml              # pytest 与 ruff 配置
```

---

## Neko 1.2.0 插件开发规范

本节列出了由宿主 `manifest.py`、`views.py`、`docs.py`、`sdk.py` 强制校验或由前端渲染接口约束的核心规则。开发新插件、更新现有插件或让 AI 生成代码时均须遵守。

### 1. 清单契约与最小权限（`plugin.json`）

| 约束维度 | 硬性要求 |
| --- | --- |
| **基础标识** | `schema_version` 固定 `"1.0"`；`id` 匹配 `^[a-z0-9][a-z0-9-]{2,47}$` 且与目录名一致；`name` / `description` / `license` 非空且 ≤ 160 字；`author` 为 `{"name": "..."}`。 |
| **版本与运行时** | `version` / `min_pa_version` 为合法 SemVer（预发布数字禁前导零），`min_pa_version` 必须与所用能力首次可用的宿主版本一致（`runtime_provider` 为 1.1.0+，工作台契约为 1.2.0+）；`runtime` 为 `{"type": "python_inproc", "entry": "plugin:MyPlugin", "timeout_sec": 15}`（超时 `1–120` 秒）。 |
| **能力声明一致** | 顶层声明了 `channels`、`hooks`、`tools`、`ui_slots`、`webhooks`、`bundled_skills`、`views`、`briefing`、`runtime_providers` 中的任一项时，必须在 `capabilities` 中声明对应能力（`runtime_providers` 对应 `runtime_provider`）。 |
| **工具分级与命名** | 工具全名 `plugin__<plugin-id>__<tool-name>` **≤ 64 字符**，`tool-name` 匹配 `^[a-z][a-z0-9_]{0,47}$`；全部声明 `"exposure": "secondary"`；`risk_level` 优先 `L0`（只读/无副作用），常规写 `L1`，高影响 `L2`；参数为自包含 Draft 2020-12 `object`（禁 `$ref`）。 |
| **Webhook 约束** | 仅支持 `POST` + `{"type": "bearer_secret", "secret_field": "<x-secret 字段>"}`；`max_body_bytes` 默认 `2 MiB` / 上限 `10 MiB`；`rate_limit_per_min` 默认 `60` / 上限 `600`；`handler` 禁与保留方法名（`on_load`、`on_unload`、`on_config_changed`、`invoke_tool`、`validate_config`、`get_status_panel`、`build_briefing_section`、`render_view`）冲突。 |
| **包体与安全约束** | 单包 ≤ `48 MiB`（归档 ≤ `24 MiB`），文件数 ≤ `4096`；禁软链、隐藏目录与 `__pycache__`；密钥字段禁设 `default`/`enum`/`const`，严禁向日志、状态面板、简报或视图回显明文密钥。 |

<details>
<summary><strong>最小权限对照表（只申请实际需要的权限）</strong></summary>

| 权限 | 适用场景与限制 |
| --- | --- |
| `secrets:own` | 访问独立 `0600` 凭证库与动态 `ctx.secret_vault`；`config_schema` 含任意 `"x-secret": true` 字段或需动态存储多实例密钥时必填。 |
| `storage:own` | 读写插件专属数据目录 `ctx.data_dir`（SQLite、本地缓存、同步游标）。 |
| `runtime:invoke` | 通过 `ctx.runtime.run_turn` 调用宿主引擎。 |
| `attention:publish` | 发布、更新和处理插件自己的关注事项与决策卡。 |
| `host:info` | 读取宿主元信息 `ctx.host_info`（端口、绑定地址、`AGENT_TOKEN` 强度）。 |
| `network:outbound:<host>` | 发起外网请求；目标域名固定时精确到域名（如 `network:outbound:api.day.app`），仅支持自建地址时使用 `network:outbound:*`。 |
| `http:webhook` | 暴露 `/api/plugins/<plugin-id>/webhooks/<endpoint>`；需同时声明 `capabilities: ["webhooks"]`、`permissions: ["http:webhook", "secrets:own"]`。 |
| `events:subscribe:<pattern>` | 订阅宿主事件（如 `events:subscribe:todo.due`、`events:subscribe:subtask.*`），`hooks` 中事件须被已授权模式覆盖。 |
| `process:spawn:<binary>` | 启动受管外部进程（如 `cloudflared`、`tailscale`）；仅 `capabilities` 含 `"service"` 时允许。**禁止**与 `runtime_provider` 混用 `process:spawn:codex` / `process:spawn:codex.exe`。 |
| `runtime:provider` | 注册动态模型执行器（1.1.0+）；声明 `capabilities: ["runtime_provider"]` 与顶层 `runtime_providers` 时必填，且要求 `min_pa_version ≥ 1.1.0`。 |
| `runtime:codex_profile` | 通过宿主 `ctx.codex_profiles` 创建隔离的 Codex CLI Profile（1.1.0+）；`runtime_providers.supports_codex_profile` 为 `true` 时必填。 |

</details>

---

### 2. 简洁配置页设计

配置页由宿主根据 `config_schema` 与 `ui_slots` 自动渲染，目标是**让普通用户在一屏内看懂并完成最小配置**：

- **只留主路径必填项**：默认展开区仅放当前模式的核心必填项；低频参数、调优项与运维开关通过 `"x-tier": "advanced"` 或 `"x-collapsed": true` 折叠。
- **按模式动态显隐**：多模式插件用 `"x-widget": "select"` / `"segmented"` 搭配 `"x-enum-labels"`，并通过 `"x-visible-when"` 与 `"x-required-when"` 联动专属字段。
- **动作按钮分层**：`ui_slots` 中仅保留 1–2 个高频动作为 `"tier": "primary"`（如「立即同步」「发送测试推送」），诊断、轮换密钥、导入等归为 `"tier": "secondary"` 并按模式过滤。
- **表单不塞长文档**：字段 `description` 限 1 句话；**禁止**在配置页或状态面板中堆砌操作教程、完整 Worker/脚本源码或 `curl` 排错命令。

> **受支持的 `config_schema` UI 扩展属性**：`x-secret`、`x-widget`（`select` / `segmented` / `url` / `time` / `multiselect` / `textarea`）、`x-group`、`x-tier`（`primary` / `advanced`）、`x-collapsed`、`x-placeholder`、`x-enum-labels`、`x-visible-when`、`x-required-when`。字段名不得以 `_configured` 结尾，且所有条件表达式（`x-visible-when` / `x-required-when` / `match_config`）均禁止引用 `x-secret` 字段。

---

### 3. 用户向教程（`docs/`）与开发者文档（`README.md`）分离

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

### 4. 插件自带 Skill（`bundled_skills`）

插件启用且配置就绪时，宿主以 `<plugin_id>:<slug>` 命名空间只读热加载随包 Skill 文件（领域提示词与分析流程），停用或卸载时自动移除（用户可在个人 `memory/skills/` 覆盖或在插件页按项关闭；插件代码严禁读写宿主 `memory/skills/`）。

- **清单硬性校验规则**：需声明 `capabilities: ["skills"]`；单插件 ≤ **4** 个；路径仅限一层 `skills/*.md`（禁路径穿越与软链），单文件 ≤ **16 KiB**；`slug` 匹配 `^[A-Za-z0-9_-]{1,64}$` 且插件内唯一；`priority` 为 `0–100`（默认 `50`）；`match_config` 禁引用 `x-secret` 字段。
- **计算与推理分离**：所有确定性数值计算（均值、Z-score、收益率、最大回撤、预算结余、SLA 等）由插件 `tools` 输出；Skill 专注**工具发现（`search_tools`）与调用编排、数据溯源核查、缺数据降级协议、异常交叉验证问题、结论模板与专业免责声明**。
- **触发词精准与敏感领域免责**：`description` 仅覆盖本插件明确场景，避免使用过于宽泛的词导致误触发；健康、金融、税务、法律等领域必须显式声明非临床诊断 / 非投资建议等边界。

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

### 5. 双模式可视化看板与按项实时渲染（`views`）

插件最多声明 **8** 个视图（需 `capabilities: ["views"]` 并实现 `render_view(self, view_id, params, ctx: ViewRenderContext) -> ViewPayload | dict | None`），一套实现统一复用于 `chat_card`、`briefing_card`、`briefing_drawer`、`plugin_preview` 及主会话 `quick_entry`。

- **按项实时渲染控制**：通过 `enabled_by_default`、`default_live_render` 与 `quick_entry`（建议只给 1 个高频主看板开启）设定默认体验；用户可在插件页**按视图独立开关**启用状态、实时渲染与快捷入口。当 `live_render=false` 时，主会话仅显示轻量占位卡，点击后再渲染。
- **工具返回联动（`_ui_view`）**：工具返回字典可附带 `"_ui_view": {"view_id": "...", "params": {...}}`，宿主自动剥离并生成持久化 `ui_cards`（单条消息上限 **2** 张），**不会把看板 HTML 灌入 LLM 上下文**；普通数据字段仍须保持精简结构化，严禁塞入 HTML。

#### Mode A：`declarative`（首选，原生 6 种组件，单视图 ≤ 12 个）

自动适配亮/暗主题、桌面/移动端且无 XSS 风险，合法 `tone` 为 `ok` / `warn` / `danger` / `info` / `neutral`：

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

- **仅输出正文片段**：可含 HTML/SVG 及内联 `<style>`/`<script>`，**严禁** `<meta>`、`<base>`、`<iframe>`、`<frame>`、`<frameset>`、`<object>`、`<embed>`、`<applet>`、`<link>`；UTF-8 体积硬上限 **256 KiB**（推荐 ≤ 32 KiB）。
- **严格离线零外链**：运行于 `sandbox="allow-scripts"`（无 `allow-same-origin`）与严格 CSP（`default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; font-src data:; connect-src 'none'; form-action 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'`），禁止外链资源与 `fetch`/`XHR`。
- **强制主题变量与桥接**：配色必须使用 `--neko-bg` / `--neko-surface` / `--neko-elevated` / `--neko-text` / `--neko-text-muted` / `--neko-border` / `--neko-accent` / `--neko-ok` / `--neko-warn` / `--neko-danger` / `--neko-chart-1..6`，严禁写死纯黑/纯白底色；宿主壳层自动同步高度（`neko:resize`），并提供 `window.nekoView.requestParams(params)` 与 `window.nekoView.askChat(prompt)`。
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
    "surfaces": ["chat_card", "briefing_card", "briefing_drawer", "plugin_preview"]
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

### 6. 每日/每周简报与历史回看（`briefing`）

声明 `capabilities: ["briefing"]`、顶层 `briefing.daily` / `briefing.weekly`（至少其一）并实现 `async def build_briefing_section(self, request: BriefingRequest) -> BriefingSection | None` 即可接入宿主统一简报中心：

- **清单字段约束**：`target_offset_days`（仅 `daily`）为 `-30` 至 `0` 的整数（默认 `-1`）；`priority` 为 `0–100`（越小越靠前）；`supports_history` 声明是否支持历史日期/历史周回看。
- **返回结构（`BriefingSection`）**：包含 `section_id`、`title`、`subtitle`、`status`（`ok`/`empty`/`stale`/`error`）、`badge`、`summary`、`metrics`（≤ **4** 项）、`highlights`（≤ **3** 条）、`alerts`（≤ **3** 条）、`sparkline`、`detail_view`（`{"view_id", "params", "label"}`）、`ask_prompt` 与 `data_as_of`。
- **只查本地快读（≤ 3 秒）**：仅读取插件本地库或轻量缓存，**严禁在简报构建中阻塞发起慢速外网同步**。
- **空数据降级与详情抽屉**：目标日/周无数据时返回 `status="empty"` 或 `None`，严禁抛未捕获异常；非连续数据源若回退至最近有效日，须在 `subtitle` 与 `data_as_of` 如实标注；简报卡片只放核心数字与提醒，复杂图表通过 `detail_view` 打开详情抽屉看板。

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
    "icon": "calendar",
    "supports_history": true,
    "priority": 30
  }
}
```

</details>

---

### 7. 动态模型执行器（`runtime_provider` / `runtime_providers`，1.1.0+）

自 **Neko 1.1.0** 起，插件可通过 `runtime_provider` 能力向宿主注册一个或多个模型执行器（参考官方实现 `plugins/neko-plugin-custom-providers/`），按声明的能力标签统一接入主聊模型选择器与后台子任务路由：

- **清单声明与权限校验**：
  - 声明 `capabilities` 包含 `"runtime_provider"`、`permissions` 包含 `"runtime:provider"` 且 `min_pa_version >= "1.1.0"`。
  - 顶层 `runtime_providers` 对象仅允许 `mode`（`"static"` 或 `"dynamic"`，默认 `"dynamic"`）、`max_instances`（整数 `1–32`，默认 `16`）和 `supports_codex_profile`（布尔，默认 `false`）。
  - 若 `supports_codex_profile` 为 `true`，必须同时申请 `"runtime:codex_profile"` 权限；**严禁**申请 `process:spawn:codex` 或 `process:spawn:codex.exe` 绕过宿主托管适配器。
- **SDK 接口与上下文注入**：
  - 插件类继承 `PluginBase` 并实现 `async def get_runtime_providers(self) -> Sequence[RuntimeProvider]`。
  - 每个实例实现 `RuntimeProvider` 协议：`descriptor() -> ProviderDescriptor`、`async def health_check() -> ProviderHealth`、`async def list_models() -> Sequence[ModelDescriptor]`、`create_runner() -> RuntimeAdapter`（标准 HTTP 协议可用 `FunctionRuntimeAdapter` 封装）与 `async def aclose() -> None`。
  - 宿主通过 `PluginContext` 注入：`ctx.secret_vault`（`PluginSecretVault`，需 `secrets:own`，支持 `list_keys` / `has` / `get` / `set` / `delete`）、`ctx.codex_profiles`（`CodexProfileFactory`，需 `runtime:codex_profile`）、`ctx.notify_providers_changed()`（配置或实例变更后异步通知宿主重新同步）与 `ctx.refresh_runtime_provider(provider_id)`（触发单个执行器模型与健康刷新）。
- **运行时校验与能力路由**：
  - 导出实例总数不得超过 `runtime_providers.max_instances`；`provider_id` 须匹配 `^[a-z][a-z0-9_-]{1,39}$`（2–40 字符），且不得与宿主内置 ID（`auto`、`local`、`agy`、`codex`、`claude`、`dsh`、`deepseek`、`ollama`）或其他已注册执行器冲突。
  - `ProviderDescriptor.badge_color` 若非空，必须匹配 `^#[0-9a-fA-F]{6}$`。
  - 通过 `ProviderCapabilities` 准确声明 `execution_kind`（`"api"` / `"codex_profile"`）、`supports_main_chat`、`supports_subtasks`、`supports_streaming`、`supports_tools`、`supports_vision`、`supports_native_tools`、`supports_reasoning_effort`、`supports_session_resume` 与 `supports_web_search`，宿主据此过滤与路由请求。
- **凭证隔离与 Codex Profile 安全约束**：
  - **严禁**在 JSON 配置草稿、服务 URL、`custom_headers` 或工具参数中保存/传入明文凭证；多实例动态密钥统一写入 `ctx.secret_vault`（独立 `0600` 存储并接入宿主全局日志脱敏），配置中仅保留 `secret_name` 引用。
  - 独立 Codex Profile 必须通过 `ctx.codex_profiles.create_adapter(CodexProfileSpec(...))` 创建，仅传递结构化参数与 `secret_name` 引用，禁止传入原始 CLI 参数、任意环境变量或明文密钥；删除实例时须调用 `cleanup_profile(profile_id)` 清理隔离目录。
  - 本地 HTTP 仅限显式放行后的回环地址（`localhost`、`127.0.0.1`、`[::1]`），非回环地址应强制使用 HTTPS。

<details>
<summary><strong><code>runtime_providers</code> 清单声明示例</strong></summary>

```json
"min_pa_version": "1.1.0",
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

## 本地调试、测试与发布流程

### 1. 本地调试与安装源
- 在隔离测试宿主的 **「插件 → 安装外部插件 → 本地目录」** 中填入 `<path-to-neko-plugins>/plugins/<plugin-id>`。
- 宿主拒绝符号链接作为安装源或出现在包内；若路径包含软链，请先解析真实路径：
  ```bash
  realpath <path-to-neko-plugins>/plugins/<plugin-id>
  ```

### 2. 静态检查与集成测试
测试套件全部在临时目录、临时数据库和模拟 CLI 中执行，不污染本机数据：

```bash
# 指向已安装 Python 和前端依赖的 Neko 1.2.0+ 宿主仓库
export PA_HOST=/absolute/path/to/neko-agent

# Node 24 构建工作台，运行 UI 及桌面 stdio 协议测试
node scripts/build_dev_projects_ui.mjs
node --test tests/*.test.mts tests/*.test.mjs

# 代码规范与导入顺序检查
"$PA_HOST/.venv/bin/ruff" check plugins scripts tests

# 运行全部插件集成与契约测试
"$PA_HOST/.venv/bin/python" -m pytest -q
```

### 3. 打包与发布流程（每次改插件必做）

Neko 运行的是安装时复制到宿主目录的独立快照，仅修改工作区源码不会自动生效。每次更新插件后请按顺序完成以下 4 步：

1. **递增版本**：更新 `plugins/<plugin-id>/plugin.json` 中的 `version`（SemVer）。
2. **重建归档与索引**：生成新的 `dist/<plugin-id>-<version>.tar.gz` 并刷新 `registry.json`（含版本号、下载地址与 SHA-256）：
   ```bash
   python3 scripts/build_registry.py
   ```
3. **跑通检查**：执行 `ruff check` 与 `pytest -q` 确认无回归。
4. **宿主端核验**：提交推送后，在 Neko 插件详情页点击 **「检查并更新」**（或重装），核对版本号与代码指纹，实测配置页、插件自带 Skill、看板预览与简报展示正常。

---

## 贡献新插件

欢迎提交 Pull Request 贡献各领域插件，提交前请核对：

- [ ] 插件位于 `plugins/<plugin-id>/`，目录名与 `plugin.json` 的 `id` 一致，包含 `LICENSE` 与开发者向 `README.md`；
- [ ] 遵循最小权限原则，工具均为 `"exposure": "secondary"` 且全名 ≤ 64 字符；
- [ ] 配置页仅保留主路径必填项，高级选项已折叠，未在表单塞入长教程或源码；
- [ ] 如含 `docs/` 教程，已与 `README.md` 职责分离、无占位截图，图片位于 `docs/assets/` 且满足 ASCII 命名与体积限制；
- [ ] 如含 `bundled_skills`，位于 `skills/*.md`（≤ 16 KiB，≤ 4 个），计算与推理分离并含免责声明；
- [ ] 如含 `views`，首选 `declarative` 6 种组件；`sandbox_html` 满足严格离线零外链、无禁用标签、`--neko-*` 主题变量、≤ 256 KiB 且提供 `fallback_markdown`；
- [ ] 如含 `briefing`，只读本地快读不阻塞外网同步，并已覆盖有数据、空数据、历史日期与周报边界测试；
- [ ] 如含 `runtime_provider`，`min_pa_version ≥ 1.1.0`，已声明 `runtime:provider`（含 Codex Profile 时加 `runtime:codex_profile` 且禁 `process:spawn:codex`），动态凭证仅存 `ctx.secret_vault` 且实例 ID 不与内置执行器冲突；
- [ ] 已运行 `python3 scripts/build_registry.py` 同步更新 `dist/` 与 `registry.json`，并通过 `ruff` 与 `pytest`。

## 许可证

本仓库采用 [MIT 协议](LICENSE)。
