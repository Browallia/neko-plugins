# Neko PA 插件仓库与开发规范

[![Registry Schema](https://img.shields.io/badge/registry-1.0-blue)](registry.json)
[![Host Version](https://img.shields.io/badge/Neko%20PA-0.9.0-green)](#当前插件清单)

本仓库是 Neko PA 的官方插件 monorepo 与发布索引，包含可独立安装的插件源码、可复现打包脚本、归档产物（`dist/`）和宿主可读索引（`registry.json`）。本文同时作为面向开发者与 AI 编码助手的**通用插件平台开发、配置体验、内置技能、可视化看板与周期简报规范**。

> **通用平台声明**：以下 `bundled_skills`、`views`、`briefing` 等扩展规范面向**任意垂直领域插件**（健康管理、股票持仓、个人记账、阅读笔记、服务器监控、日程习惯等）统一开放，宿主零领域硬编码。

---

## 当前插件清单

当前适配的 Neko PA 宿主契约版本为 **0.9.0**（各插件的最低兼容版本见下表 `min_pa_version`）。

| 插件 ID | 当前版本 | 最低宿主版本 | 能力（Capabilities） | 说明 |
| --- | --- | --- | --- | --- |
| [`neko-plugin-bark`](plugins/neko-plugin-bark/README.md) | `0.1.3` | `0.5.0` | `channel` `hooks` `tools` `ui_slots` | Bark iOS 推送，支持待办、复盘、子任务状态、确认卡与安全审批分类提醒 |
| [`neko-plugin-tunnel`](plugins/neko-plugin-tunnel/README.md) | `0.1.0` | `0.6.0` | `service` `tools` `ui_slots` | 零服务器成本的家庭主机远程 HTTPS 隧道（Tailscale Serve / Cloudflare Tunnel），含健康自检与手机扫码 |
| [`neko-plugin-apple-health`](plugins/neko-plugin-apple-health/README.md) | `0.5.1` | `0.9.0` | `webhooks` `tools` `hooks` `ui_slots` `skills` `views` `briefing` | 苹果健康与体能训练本地同步、只读确定性分析、内置日常/周度教练 Skill、双模式健康看板与每日/每周简报融合 |

---

## 从 Neko PA 安装插件

打开 Neko PA「**插件 → 安装外部插件**」，任选以下一种来源。安装后在插件详情页核对**代码指纹（SHA-256）与权限列表**，确认无误再点击启用。

1. **官方索引（推荐）**：填写本仓库公开的 `registry.json` HTTPS 地址（或本地签出目录中的 `<path-to-neko-plugins>/registry.json`），从列表中直接安装；发布时 `registry.json` 与 `dist/*.tar.gz` 必须同步提交。
2. **本地目录**：填写仓库根目录 `<path-to-neko-plugins>` 并指定目标插件 ID，或直接填写插件子目录 `<path-to-neko-plugins>/plugins/<plugin-id>`。
3. **GitHub 仓库**：填写已发布的 HTTPS 仓库地址并指定目标插件 ID。

> **注意**：宿主安装外部插件时会复制一份独立快照到宿主安装目录，并拒绝作为安装源或位于包内的符号链接。如果某插件与宿主内置渠道共用相同 `id`（例如 `neko-plugin-bark`），请先在隔离宿主实例中验证外部版本。

---

## 仓库目录结构

```text
neko-plugins/
├── plugins/
│   └── <plugin-id>/            # 目录名必须与 plugin.json 的 id 完全一致
│       ├── plugin.json         # 插件清单（契约核心）
│       ├── plugin.py           # 入口模块（继承 PluginBase）
│       ├── LICENSE             # 独立许可证
│       ├── README.md           # 开发者向说明（架构、接口、联调、排错）
│       ├── skills/             # 插件内置 Skill（可选，需声明 capabilities: ["skills"]）
│       │   └── *.md
│       └── docs/               # 用户向图文配置教程（可选，推荐）
│           ├── guide.md        # 面向普通用户的最短上手教程
│           └── assets/         # 教程配图（PNG / JPEG / WebP）
├── dist/                       # scripts/build_registry.py 生成的可复现 tar.gz 归档
├── registry.json               # 插件索引（含版本、下载地址与 SHA-256）
├── scripts/build_registry.py   # 打包与索引生成脚本
├── tests/                      # 基于宿主 PluginManager 的集成与契约测试
└── pyproject.toml              # pytest 与 ruff 配置
```

---

## 插件开发与体验规范

以下规范由宿主 `backend/plugins/manifest.py`、`views.py`、`docs.py`、`sdk.py` 强制校验或由前端渲染契约约束，开发新插件与迭代旧插件均须遵守。

### 1. 插件结构与清单规范（`plugin.json`）

#### 必填顶层字段
- `schema_version`：固定为 `"1.0"`。
- `id`：匹配 `^[a-z0-9][a-z0-9-]{2,47}$`，必须与 `plugins/<plugin-id>/` 目录名一致。
- `name` / `description` / `license`：非空字符串，长度 `≤ 160`。
- `author`：`{"name": "<作者名>"}`。
- `version` / `min_pa_version`：合法 SemVer（预发布数字禁止前导零），且 `min_pa_version` 不得高于当前宿主版本（`0.9.0`）。
- `runtime`：`{"type": "python_inproc", "entry": "plugin:MyPlugin", "timeout_sec": 15}`（超时范围 `1–120` 秒，入口类继承 `backend.plugins.sdk.PluginBase`）。
- `capabilities` / `permissions`：去重字符串数组；声明了某类扩展字段（`channels`、`hooks`、`tools`、`ui_slots`、`webhooks`、`bundled_skills`、`views`、`briefing`）时，必须在 `capabilities` 中声明对应能力。

#### 可选顶层字段
`repository`（必须为 `https://`）、`config_schema`、`channels`、`hooks`、`tools`、`ui_slots`、`webhooks`、`bundled_skills`、`briefing`、`views`、`i18n`、`docs`。

#### 能力与最小权限原则
只申请插件实际需要的权限，避免过度授权：

| 权限声明 | 用途与约束 |
| --- | --- |
| `secrets:own` | 访问插件隔离凭证库（`0600` 权限独立存储）。只要 `config_schema` 中存在任意 `"x-secret": true` 字段，就必须声明此权限。 |
| `storage:own` | 读写插件专属数据目录 `ctx.data_dir`（如 SQLite 数据库、游标状态）。 |
| `host:info` | 读取宿主运行时元信息 `ctx.host_info`（端口、绑定地址、`AGENT_TOKEN` 强度等）。 |
| `network:outbound` / `network:outbound:<host>` / `network:outbound:*` | 发起对外网络请求；域名固定时优先精确到具体域名（如 `network:outbound:api.day.app`），确需支持用户自建地址时再使用 `network:outbound:*`。 |
| `http:webhook` | 暴露入站 Webhook 端点 `/api/plugins/<plugin-id>/webhooks/<endpoint>`。须同时声明 `capabilities: ["webhooks"]`、`permissions: ["http:webhook", "secrets:own"]` 与 `webhooks` 数组。 |
| `events:subscribe:<pattern>` | 订阅宿主事件（如 `events:subscribe:todo.due`、`events:subscribe:subtask.*`），`hooks` 中声明的每个事件必须被已授权模式匹配。 |
| `process:spawn:<binary>` | 启动受管外部进程（如 `cloudflared`、`tailscale`）；仅在 `capabilities` 包含 `"service"` 时允许。 |

#### Webhook 契约要点
- 仅支持 `POST`，鉴权必须使用 `{"type": "bearer_secret", "secret_field": "<已声明 x-secret 的字段>"}`。
- `max_body_bytes` 默认 `2 MiB`、上限 `10 MiB`；`rate_limit_per_min` 默认 `60`、上限 `600`。
- `handler` 不得与保留方法名（`on_load`、`on_unload`、`on_config_changed`、`invoke_tool`、`validate_config`、`get_status_panel`、`build_briefing_section`、`render_view`）冲突。

#### 工具声明与分级原则（`tools`）
- **命名上限**：工具注册到宿主后的全名为 `plugin__<plugin-id>__<tool-name>`，总长度**不得超过 64 字符**，且 `tool-name` 须匹配 `^[a-z][a-z0-9_]{0,47}$`。
- **暴露层级**：所有插件工具必须声明 `"exposure": "secondary"`，作为二级工具按需发现，禁止挤占主会话核心工具上下文。
- **风险分级（`risk_level`）**：
  - `L0`：只读查询、安全通知、无破坏性副作用的操作（优先把插件工具设计为 `L0`）。
  - `L1`：可逆的常规写操作或受控状态变更。
  - `L2`：高影响、外部副作用显著或需显式风险把关的操作。
- **参数 Schema**：必须为自包含的 JSON Schema Draft 2020-12 `object`（禁止 `$ref` / `$dynamicRef` / `$recursiveRef`），建议设 `"additionalProperties": false`。

#### 包体与安全红线
- 单包大小上限 `48 MiB`（下载归档上限 `24 MiB`），文件总数上限 `4096`。
- 包内严禁包含符号链接、隐藏目录或 `__pycache__`；密钥字段禁止声明 `default` / `enum` / `const`，且严禁将敏感值回显到日志或状态面板（宿主会对 `status_panel`、简报与视图返回体自动脱敏，插件自身也应避免拼接明文密钥）。

---

### 2. 配置页极简 UX 规范

插件配置页由宿主根据 `config_schema` 与 `ui_slots` 自动渲染，目标是**让普通用户在一屏内看懂并完成最小配置**。

- **只留主路径必填项**：默认展开区域仅放当前模式下普通用户必须填写的核心字段；低频参数、调优项、运维开关通过 `"x-tier": "advanced"` 或 `"x-collapsed": true` 收起。
- **按模式动态显隐**：多模式插件使用模式选择器（`"x-widget": "select"` 或 `"x-widget": "segmented"` 搭配 `"x-enum-labels"`），并用 `"x-visible-when"` 与 `"x-required-when"` 联动各模式的专属字段，避免无关输入框同时铺满页面。
- **动作按钮分层**：在 `ui_slots`（`settings.panel` / `settings.status_card`）中，仅保留 1–2 个常用高频操作为 `"tier": "primary"`（如「立即同步」「启动隧道」「发送测试推送」），诊断、令牌轮换、离线导入等次级动作标记为 `"tier": "secondary"`，并可配合 `x-visible-when` 按模式过滤。
- **禁止把文档塞进表单**：
  - 字段 `description` 只写 1 句话说明（用途或取值格式）；
  - **禁止**在配置页表单、字段描述或状态面板里堆砌长教程、Worker 完整源码、Shell/curl 命令或排查手册；
  - 配置页负责「填值、保存、执行动作、看状态」，完整操作步骤统一交给独立教程文档（`docs`）。

> **可用的 `config_schema` 界面扩展属性**（均受 `manifest.py` 校验）：
> `x-secret`、`x-widget`（`select` / `segmented` / `url` / `time` / `multiselect` / `textarea`）、`x-group`、`x-tier`（`primary` / `advanced`）、`x-collapsed`、`x-placeholder`、`x-enum-labels`、`x-visible-when`、`x-required-when`。注意字段名不能以 `_configured` 结尾，且 `x-required-when` 与 `docs`/`ui_slots`/`bundled_skills` 的 `match_config`/`x-visible-when` 条件禁止引用 `x-secret` 字段。

---

### 3. 图文教程（`docs/`）编写规范

宿主支持在插件详情页打开**内置图文配置教程抽屉**（通过 `plugin.json` 的 `docs` 字段声明，未声明时回退读取插件根目录 `README.md`）。

#### 严格区分两类文档，职责不重叠
| 文档位置 | 目标读者 | 应该写什么 | 不应该写什么 |
| --- | --- | --- | --- |
| `plugins/<id>/docs/*.md` | **普通终端用户** | 1–3 分钟跑通的**最短操作路径**、按模式分主题的步骤、清晰配图与常见错误一句提示 | 内部架构、API/Webhook 协议细节、大段源码、curl 联调命令、Base64 编码推导 |
| `plugins/<id>/README.md` | **开发者 / 运维 / AI** | 模块职责、数据模型、Schema/Webhook 契约、联调命令、安全边界、二次开发说明 | 与 `docs/` 逐字重复的新手点按截图教程 |

#### 在 `plugin.json` 中声明 `docs`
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
宿主强制校验约束：
- `entry` 与每个 `topic.path` 必须以 `docs/`、`templates/` 开头（或为 `README.md`）且以 `.md` 结尾，单篇 Markdown 上限 **256 KiB**；
- `topics` 最多 **12** 项，`quick_links` 最多 **8** 项且链接必须为公开 `https://`；
- 善用 `match_config` 按用户当前所选模式自动切换对应主题和快捷链接，让用户只看到自己要走的那一条路径。

#### 内容写作准则
- **按使用模式拆路径**：如果插件有多种接入方式，按模式拆分独立小节或独立 `topic`，不要把 3–4 种方案混在同一篇线性长文里。
- **单步 ≤ 3 行人话**：每个操作步骤只表达一个动作（如「点击 XX → 复制 YY → 粘贴到 ZZ」），避免在步骤中穿插原理长篇大论。
- **源码与模板外置**：若需要用户部署脚本（如 Cloudflare Worker），将源码放到 `templates/` 目录或提供一键复制模板，不要在用户教程正文中贴数百行代码。

#### 配图硬性红线
- **禁止占位图上架**：严禁提交或发布带有「待替换」「TODO」「占位截图」「示意图待补」字样的未完成图片；截图未就绪时先不引用图片，待真实截图脱敏后再随版本一同发布。
- **存放路径与命名**：所有配图放在插件包内 `docs/assets/` 下，使用**纯 ASCII、小写、无空格、无特殊字符**的文件名（如 `step-01-copy-key.webp`），Markdown 中使用相对路径引用（如 `assets/step-01-copy-key.webp`）。
- **格式与体积控制**（宿主 `backend/plugins/docs.py` 硬校验）：
  - 仅允许 **PNG（`.png`）、JPEG（`.jpg`/`.jpeg`）、WebP（`.webp`）**，且文件魔数必须与扩展名匹配（不支持 SVG/GIF）；
  - 单张图片硬上限 **1 MiB**，单个插件全部图片总计硬上限 **6 MiB**；
  - **推荐做法**：优先导出为 WebP（次选压缩后的 PNG），单图尽量控制在 **200–400 KiB** 以内，并对截图中的真实 Token、邮箱、域名做好脱敏。

---

### 4. 插件内置 Skill 规范（`bundled_skills`）

自宿主 **0.9.0** 起，任意垂直领域插件均可随包携带专用方法论 Skill（例如健康分析教练、股票财报复盘、个人记账月结、服务器告警排障等），在插件启用且配置就绪时由宿主热加载进技能索引，停用或卸载时自动回收。

#### 清单声明方式
需在 `capabilities` 中包含 `"skills"`，并在顶层声明 `bundled_skills` 数组（支持简写字符串或对象形式）：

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

宿主 `manifest.py` 强制校验约束：
- 单个插件最多声明 **4** 个内置 Skill；
- `path` 必须位于 `skills/*.md`（仅允许一层目录，严禁路径穿越或符号链接），单文件大小上限 **16 KiB**；
- `slug` 匹配 `^[A-Za-z0-9_-]{1,64}$` 且插件内唯一；`priority` 为 `0–100` 的整数（默认 `50`）；
- `match_config`（可选）与 `config_schema` 严格匹配，禁止引用 `x-secret` 字段。

#### 文件格式与编写准则
- **元数据头**：首行使用 Neko 标准单行注释头 `<!-- {"title": "...", "trigger": "...", "executor": "main"} -->`（兼容标准 YAML Frontmatter）；`trigger` 应精准描述适用场景，避免宽泛词抢占其他领域对话。
- **计算与推理分离**：所有确定性统计计算（均值、Z-score、收益率、最大回撤、预算结余、SLA 可用率等）必须由插件 `tools` 确定性输出；`SKILL.md` 只沉淀**工具调用编排、数据溯源核查、缺数据降级协议、异常交叉验证问题、结论模板与专业边界/免责声明**。
- **工具发现与引用**：在 Skill 中指导模型先通过 `search_tools` 发现并调用插件二级工具（命名空间 `plugin__<plugin-id>__<tool-name>`）。
- **只读与用户覆盖**：宿主以 `<plugin_id>:<slug>` 命名空间只读加载插件 Skill，用户可在个人 `memory/skills/` 中覆盖同名 Skill 或在插件页按项关闭；插件代码严禁直接读写宿主 `memory/skills/` 目录。
- **高敏领域免责**：医疗健康、金融投资、税务法律等垂直领域的 Skill 必须明确包含非临床诊断 / 非投资建议等免责声明。

---

### 5. 主会话与抽屉可视化看板规范（`views`）

自宿主 **0.9.0** 起，插件可声明结构化可视化看板，并统一复用于 **主会话消息卡片（`chat_card`）**、**简报下钻抽屉（`briefing_drawer`）**、**主会话快捷入口（`quick_entry`）** 与 **插件配置页即时预览（`plugin_preview`）**。

#### 清单声明与按项实时渲染开关
需在 `capabilities` 中包含 `"views"`，在顶层声明 `views` 数组（单插件最多 **8** 个视图），并在插件类中实现 `async def render_view(self, view_id, params, ctx: ViewRenderContext) -> ViewPayload | dict | None`：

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

关键字段说明：
- `mode`：`declarative`（首选，原生积木）或 `sandbox_html`（高级离线自定义 HTML）；
- `quick_entry`：布尔值或配置对象，开启后出现在主会话快捷入口栏（建议只给 1 个最高频主看板开启）；
- `default_live_render`：控制是否在工具返回时默认即时渲染。用户可在宿主插件设置页**按视图独立开关** `enabled` / `live_render` / `quick_entry`；当 `live_render=false` 时，主会话仅展示轻量占位卡，点击后再按需渲染，适合较重的高级分析看板；
- `default_params` 必须满足 `params_schema`（Draft 2020-12）。

#### 双渲染模式规范

##### Mode A：`declarative`（首选，原生 6 种积木）
返回 `ViewPayload(mode="declarative", spec={"blocks": [...], "empty_message": "...", "disclaimer": "..."})`，由宿主原生组件渲染，自动适配亮/暗主题、桌面/移动端与零 XSS 审查。支持的 6 种标准积木（`VIEW_DECLARATIVE_BLOCKS`，单视图最多 12 个积木）：

| 积木 `type` | 适用场景（跨领域通用） | 核心字段 |
| --- | --- | --- |
| `kpi_grid` | 恢复度/步数、组合收益率/回撤、本月收支/结余、服务可用率 | `items: [{label, value, unit?, delta?, tone?, sparkline?}]`, `columns?` (1–4) |
| `bar_line_chart` | 睡眠柱状+HRV 折线、收益柱状+基准折线、收支对比、QPS+延迟 | `labels`, `series: [{name, kind: "bar"\|"line"\|"area", values, unit?, tone?}]`, `reference_band?` |
| `stacked_bar` | 睡眠四分期占比、资产配置比例、支出分类构成、磁盘/内存占比 | `segments: [{label, value, tone?, display?}]` 或多行 `rows` |
| `heatmap_calendar` | 每日打卡/运动强度、交易盈亏热力、阅读时长、错误分布 | `cells: [{date, value, level? (0–4), note?}]`, `unit?` |
| `alert_list` | 生理异常提醒、风控预警、预算超支提示、节点告警与建议 | `items: [{tone?, title?, text, suggestion?}]` |
| `data_table` | 训练明细、持仓列表、大额账单明细、慢接口排行 | `columns: [{key, label, align?}]`, `rows`, `empty_text?` |

> 合法语义色调 `tone`：`ok`、`warn`、`danger`、`info`、`neutral`。

##### Mode B：`sandbox_html`（高级离线交互兜底与安全红线）
当原生 6 积木无法表达特定领域可视化（如睡眠甘特图、K 线叠加图、自定义桑基/拓扑图）时，可使用 `mode="sandbox_html"`，但**必须严格遵守以下安全与体验红线**（由宿主 `backend/plugins/views.py` 与前端 `buildSandboxedSrcDoc` 双重强校验）：
- **仅返回正文片段**：输出 HTML/SVG/内联 `<style>`/`<script>` 片段，**严禁**包含 `<meta>`、`<base>`、`<iframe>`、`<frame>`、`<frameset>`、`<object>`、`<embed>`、`<applet>`、`<link>` 标签；
- **体积上限**：UTF-8 编码体积硬上限 **256 KiB**（推荐控制在 32 KiB 以内）；
- **严格离线零外链**：宿主在 `sandbox="allow-scripts"`（绝不启用 `allow-same-origin`）下注入严格 CSP（`default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; font-src data:; connect-src 'none'; form-action 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'`），禁止任何外链 JS/CSS/字体/图片或 `fetch`/`XHR`；
- **强制主题适配**：所有色彩必须使用宿主注入的 `--neko-*` CSS 变量（`--neko-bg`、`--neko-surface`、`--neko-elevated`、`--neko-text`、`--neko-text-muted`、`--neko-border`、`--neko-accent`、`--neko-ok`、`--neko-warn`、`--neko-danger`、`--neko-chart-1..6`），严禁写死纯白/纯黑底色；
- **高度上报与轻量桥接**：宿主壳层会通过 `ResizeObserver` 与 `window.parent.postMessage({ type: "neko:resize", ... }, "*")` 自动同步高度，并提供 `window.nekoView.requestParams(params)`（切换时间窗/筛选重渲染）与 `window.nekoView.askChat(prompt)`（发起追问）；
- **降级必填**：无论 Mode A 还是 Mode B，都应返回简洁可读的 `fallback_markdown`，供纯文本导出、LLM 摘要与无障碍场景使用；无数据时返回清晰的 `status="empty"` 提示态，禁止抛异常。

#### 工具返回联动（`_ui_view`）
插件工具可在返回字典中附带 `_ui_view` 引用，让对话查询自动呈现对应看板：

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

- 宿主会自动剥离 `_ui_view` 并转为持久化 `ui_cards`（单条消息上限 **2** 张，遵循每项视图的 `enabled` / `live_render` 偏好），**不会把整段看板 HTML 灌入 LLM 上下文**；
- 工具返回体仍须保留精简结构化数据供模型准确回答，严禁把 HTML 字符串放进普通数据字段。

---

### 6. 每日简报 / 每周报告与历史回看规范（`briefing`）

自宿主 **0.9.0** 起，任意插件均可接入宿主统一简报中心，提供 **每日简报（如昨日复盘）**、**每周报告（可配置周期调度）** 与 **任意历史日期回看**，用户可在插件设置页按项控制开关、信息密度（`compact`/`detailed`）与模块显隐。

#### 清单声明方式
需在 `capabilities` 中包含 `"briefing"`，在顶层声明 `briefing.daily` / `briefing.weekly`（至少其一），并在插件类中实现异步方法 `async def build_briefing_section(self, request: BriefingRequest) -> BriefingSection | None`：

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

字段约束（`manifest.py` 强校验）：
- `target_offset_days`（仅 `daily` 允许）：`-30` 至 `0` 的整数，默认 `-1`（昨日）；
- `priority`：`0–100` 的整数，数值越小排序越靠前；
- `supports_history`：是否支持用户在历史日期/历史周回看该插件板块。

#### 契约与性能容错红线
- **返回结构（`BriefingSection`）**：包含 `section_id`、`title`、`subtitle`、`status`（`ok` / `empty` / `stale` / `error`）、`badge`、`summary`、`metrics`（最多 **4** 项）、`highlights`（最多 **3** 条）、`alerts`（最多 **3** 条）、`sparkline`（可选迷你折线）、`detail_view`（`{"view_id", "params", "label"}`，点击直接下钻抽屉看板）、`ask_prompt`（一键「让 Neko 解读」提示词）与 `data_as_of`。
- **只查本地快读**：简报构建运行在统一超时保护内，必须在 **≤ 3 秒**内完成，只读取插件本地数据库或轻量缓存，**严禁在 `build_briefing_section` 中阻塞发起慢速外网同步**。
- **空数据与历史日期优雅处理**：目标日期或目标周无数据时，返回 `status="empty"` 的清晰提示态（或 `None`），严禁抛出未捕获异常影响宿主与其他插件的简报生成；非连续交易日类数据源若回退至最近有效日，须在 `subtitle` 与 `data_as_of` 中如实标注实际数据日期。
- **主会话轻量、抽屉下钻**：简报卡片只放核心数字、亮点与提醒，复杂图表通过 `detail_view` 指向 `views` 中的看板渲染。

---

## 本地调试、发布与验证闭环

### 1. 本地调试与安装源
- **直接目录安装**：在隔离测试宿主的「插件 → 安装外部插件 → 本地目录」中填入 `<path-to-neko-plugins>/plugins/<plugin-id>`。
- **不要用软链作为安装源**：宿主会拒绝指向软链的安装目录，也会拒绝包内软链。如工作流中需要从软链路径定位仓库，请先用 `realpath` 解析出真实路径：

```bash
realpath <path-to-neko-plugins>/plugins/<plugin-id>
```

### 2. 代码质量检查与集成测试
使用宿主 Python 环境运行静态检查与完整测试套件（测试全部在临时目录、临时数据库与模拟 CLI 下执行，不污染本机数据）：

```bash
# 指定 Neko PA 宿主仓库路径
export PA_HOST=<path-to-personal-agent>

# 代码规范与导入顺序检查
"$PA_HOST/.venv/bin/ruff" check plugins scripts tests

# 运行插件全量集成测试
"$PA_HOST/.venv/bin/python" -m pytest -q
```

### 3. 标准发布与更新闭环（必做清单）

每次修改已有插件的源码、配置 Schema 或文档后，**必须完整走完以下 4 步**，否则宿主安装或更新时仍会运行旧快照：

1. **升级版本号**：在目标插件的 `plugins/<plugin-id>/plugin.json` 中递增 `version`（SemVer）。
2. **重建归档与索引**：运行打包脚本，生成新的 `dist/<plugin-id>-<version>.tar.gz` 并刷新 `registry.json` 中的 `latest_version`、`download_url` 与 `sha256`：
   ```bash
   python3 scripts/build_registry.py
   ```
3. **跑通验证**：执行 `ruff check` 与 `pytest -q`，确认清单校验、权限声明、打包产物与核心功能全部通过。
4. **宿主端更新核验**：提交并推送后，在 Neko PA 宿主的插件详情页点击「**检查并更新**」（或卸载重装），核对新版本号与新代码指纹，重新启用并在界面中实测配置页、状态面板、内置 Skill、看板预览与简报显示无误。

> **为什么不能只改源码不重装？** Neko PA 运行的是安装时复制到宿主目录的独立快照；普通重载只重读已安装快照，不会自动同步你工作区中的源码改动。

---

## 贡献新插件

欢迎通过 Pull Request 提交新插件，请确保满足以下检查项：

- [ ] 插件放在 `plugins/<plugin-id>/`，目录名与 `plugin.json` 的 `id` 一致，附带 `LICENSE`、`README.md`；
- [ ] 已遵循最小权限原则，工具全部为 `"exposure": "secondary"` 且全名 ≤ 64 字符；
- [ ] 配置页仅保留主路径核心字段，高级/低频选项已折叠或归入 `advanced`，未在表单中塞入长教程或源码；
- [ ] 如含 `docs/` 图文教程，已按模式拆分步骤，无占位截图，所有图片位于 `docs/assets/` 且满足纯 ASCII 命名与体积限制；
- [ ] 如含 `bundled_skills`，文件位于 `skills/*.md`（≤ 16 KiB，≤ 4 个），计算与推理职责分离，且包含领域降级与免责声明；
- [ ] 如含 `views`，优先使用 `declarative` 6 种积木；若使用 `sandbox_html`，确保严格离线零外链、无禁用标签、使用 `--neko-*` 主题变量、≤ 256 KiB 且提供 `fallback_markdown`；
- [ ] 如含 `briefing`，已补充单测覆盖有数据、空数据、历史日期与周报边界，且仅查本地快读不阻塞外部同步；
- [ ] 已运行 `python3 scripts/build_registry.py` 更新 `dist/` 与 `registry.json`，并补充对应的 `tests/` 用例通过 `ruff` 与 `pytest`。
