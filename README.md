# Neko PA 插件仓库与开发规范

[![Registry Schema](https://img.shields.io/badge/registry-1.0-blue)](registry.json)
[![Host Version](https://img.shields.io/badge/Neko%20PA-0.8.0-green)](#当前插件清单)

本仓库是 Neko PA 的官方插件 monorepo 与发布索引，包含可独立安装的插件源码、可复现打包脚本、归档产物（`dist/`）和宿主可读索引（`registry.json`）。本文同时作为面向开发者与 AI 编码助手的**插件开发、配置体验与图文教程规范**。

---

## 当前插件清单

当前适配的 Neko PA 宿主契约版本为 **0.8.0**（各插件的最低兼容版本见下表 `min_pa_version`）。

| 插件 ID | 当前版本 | 最低宿主版本 | 能力（Capabilities） | 说明 |
| --- | --- | --- | --- | --- |
| [`neko-plugin-bark`](plugins/neko-plugin-bark/README.md) | `0.1.3` | `0.5.0` | `channel` `hooks` `tools` `ui_slots` | Bark iOS 推送，支持待办、复盘、子任务状态、确认卡与安全审批分类提醒 |
| [`neko-plugin-tunnel`](plugins/neko-plugin-tunnel/README.md) | `0.1.0` | `0.6.0` | `service` `tools` `ui_slots` | 零服务器成本的家庭主机远程 HTTPS 隧道（Tailscale Serve / Cloudflare Tunnel），含健康自检与手机扫码 |
| [`neko-plugin-apple-health`](plugins/neko-plugin-apple-health/README.md) | `0.2.0` | `0.7.0` | `webhooks` `tools` `hooks` `ui_slots` | 苹果健康与体能训练本地同步（Reverse-Bark 中继 / 坚果云 WebDAV / 直连 Webhook / 历史归档导入）与只读健康分析 |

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

以下规范由宿主 `backend/plugins/manifest.py`、`docs.py`、`sdk.py` 强制校验或由前端渲染契约约束，开发新插件与迭代旧插件均须遵守。

### 1. 插件结构与清单规范（`plugin.json`）

#### 必填顶层字段
- `schema_version`：固定为 `"1.0"`。
- `id`：匹配 `^[a-z0-9][a-z0-9-]{2,47}$`，必须与 `plugins/<plugin-id>/` 目录名一致。
- `name` / `description` / `license`：非空字符串，长度 `≤ 160`。
- `author`：`{"name": "<作者名>"}`。
- `version` / `min_pa_version`：合法 SemVer（预发布数字禁止前导零），且 `min_pa_version` 不得高于当前宿主版本（`0.8.0`）。
- `runtime`：`{"type": "python_inproc", "entry": "plugin:MyPlugin", "timeout_sec": 15}`（超时范围 `1–120` 秒，入口类继承 `backend.plugins.sdk.PluginBase`）。
- `capabilities` / `permissions`：去重字符串数组；声明了某类扩展字段（`channels`、`hooks`、`tools`、`ui_slots`、`webhooks`、`bundled_skills`）时，必须在 `capabilities` 中声明对应能力。

#### 可选顶层字段
`repository`（必须为 `https://`）、`config_schema`、`channels`、`hooks`、`tools`、`ui_slots`、`webhooks`、`bundled_skills`、`i18n`、`docs`。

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
- `handler` 不得与保留方法名（`on_load`、`on_unload`、`on_config_changed`、`invoke_tool`、`validate_config`、`get_status_panel`）冲突。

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
- 包内严禁包含符号链接、隐藏目录或 `__pycache__`；密钥字段禁止声明 `default` / `enum` / `const`，且严禁将敏感值回显到日志或状态面板（宿主会对 `status_panel` 自动脱敏，插件自身也应避免拼接明文密钥）。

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
> `x-secret`、`x-widget`（`select` / `segmented` / `url` / `time` / `multiselect` / `textarea`）、`x-group`、`x-tier`（`primary` / `advanced`）、`x-collapsed`、`x-placeholder`、`x-enum-labels`、`x-visible-when`、`x-required-when`。注意字段名不能以 `_configured` 结尾，且 `x-required-when` 与 `docs`/`ui_slots` 的 `match_config`/`x-visible-when` 条件禁止引用 `x-secret` 字段。

---

### 3. 图文教程（`docs/`）编写规范

宿主 0.8.0 支持在插件详情页打开**内置图文配置教程抽屉**（通过 `plugin.json` 的 `docs` 字段声明，未声明时回退读取插件根目录 `README.md`）。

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
      "match_config": { "sync_mode": ["reverse_bark"] }
    }
  ],
  "quick_links": [
    {
      "label": "官方控制台",
      "url": "https://example.com",
      "match_config": { "sync_mode": ["reverse_bark"] }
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
4. **宿主端更新核验**：提交并推送后，在 Neko PA 宿主的插件详情页点击「**检查并更新**」（或卸载重装），核对新版本号与新代码指纹，重新启用并在界面中实测配置页、状态面板与图文教程显示无误。

> **为什么不能只改源码不重装？** Neko PA 运行的是安装时复制到宿主目录的独立快照；普通重载只重读已安装快照，不会自动同步你工作区中的源码改动。

---

## 贡献新插件

欢迎通过 Pull Request 提交新插件，请确保满足以下检查项：

- [ ] 插件放在 `plugins/<plugin-id>/`，目录名与 `plugin.json` 的 `id` 一致，附带 `LICENSE`、`README.md`；
- [ ] 已遵循最小权限原则，工具全部为 `"exposure": "secondary"` 且全名 ≤ 64 字符；
- [ ] 配置页仅保留主路径核心字段，高级/低频选项已折叠或归入 `advanced`，未在表单中塞入长教程或源码；
- [ ] 如含 `docs/` 图文教程，已按模式拆分步骤，无占位截图，所有图片位于 `docs/assets/` 且满足纯 ASCII 命名与体积限制；
- [ ] 已运行 `python3 scripts/build_registry.py` 更新 `dist/` 与 `registry.json`，并补充对应的 `tests/` 用例通过 `ruff` 与 `pytest`。
