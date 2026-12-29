# Neko 插件开发规范与协议手册（Protocol v2.0 / SDK 1.5，宿主 v1.8.2）

[← 返回仓库首页](../README.md) · [贡献指南](../CONTRIBUTING.md) · [AI Agent 指南](../AGENTS.md)

本文档面向插件开发者与 AI 编程助手，以 **[Neko v1.8.2](https://github.com/Browallia/neko-agent/tree/v1.8.2)** 为本仓开发和全量验证基线。各插件仍按实际使用的能力和权限声明 `min_pa_version`；已有插件可保留较早的兼容下限，不能仅凭 SDK 版本判断兼容性。

协议的核心原则是 **主会话保持轻量、按端口授权、按需隔离、接口向后兼容、通知先在本地过滤**：受信代码可在进程内运行，需要隔离时由宿主管理沙箱进程；工具强制 `secondary`，统一使用公开 SDK、摘要/Dreaming 三层隐私控制、默认隔离的沙箱工作台以及基于公开接口的跨插件事件协作。

## 目录

- [仓库目录结构](#仓库目录结构)
- [核心约束（静态与运行时校验）](#核心约束静态与运行时校验)
- [清单规范（`plugin.json`）](#清单规范pluginjson)
  - [`schema_version`: `"2.0"` vs `"1.0"` 差异](#schema_version-20-vs-10-差异)
  - [运行时与升级权限复核](#运行时与升级权限复核)
  - [能力与最低宿主版本对照表](#能力与最低宿主版本对照表)
  - [最小权限与三层网络权限表](#最小权限与三层网络权限表)
- [核心接口规范](#核心接口规范)
  - [1. `neko_plugin_sdk 1.5` 与受管 `ctx.http`](#1-neko_plugin_sdk-15-与受管-ctxhttp)
  - [2. 统一摘要（`DigestProvider`）与 Dreaming 三层隐私控制](#2-统一摘要digestprovider与-dreaming-三层隐私控制)
  - [3. 独立工作台隔离与 `HostBridge v1`](#3-独立工作台隔离与-hostbridge-v1)
  - [4. 其余能力速查](#4-其余能力速查)
- [接口兼容、通知过滤、幂等与安全规范](#接口兼容通知过滤幂等与安全规范)
  - [1. 宿主与跨插件接口兼容](#1-宿主与跨插件接口兼容)
  - [2. 避免随意新增底层事件、协议或常驻机制](#2-避免随意新增底层事件协议或常驻机制)
  - [3. 外部轮询与事件上报：过滤重复、幂等与限流](#3-外部轮询与事件上报过滤重复幂等与限流)
  - [4. 最小权限、凭据保护与外部文本隔离](#4-最小权限凭据保护与外部文本隔离)
- [本地测试与发布流程](#本地测试与发布流程)
- [提 PR 前自查要点](#提-pr-前自查要点)

---

## 仓库目录结构

```text
neko-plugins/
├── README.md                   # 仓库首页（用户安装、官方插件一览、快速入门与 AI Prompt）
├── CONTRIBUTING.md             # 贡献指南（协作接口、安全与公开仓库规范、PR 流程）
├── AGENTS.md                   # AI 编程助手常用规则与验证命令
├── docs/
│   └── DEVELOPMENT.md          # 本文档：完整插件开发协议与规范手册
├── assets/                     # 根 README 与 DEVELOPMENT.md 使用的 2× PNG 架构图（不打包进任何插件）
├── plugins/<plugin-id>/        # 目录名必须与 plugin.json 的 id 一致
│   ├── plugin.json             # 清单（接口、能力、权限、config_schema）
│   ├── plugin.py               # Python 插件入口（静态主题无入口）
│   ├── LICENSE / README.md     # 独立许可证与开发者文档
│   ├── skills/*.md             # 可选：插件 Skill（≤ 4 个，单文件 ≤ 16 KiB）
│   ├── ui/ & ui_src/           # 可选：工作台产物（ui_src/ 打包自动排除）
│   └── docs/                   # 推荐：用户图文教程（仅 PNG/JPEG/WebP）
├── dist/ & registry.json       # scripts/build_registry.py 生成的归档与索引
├── catalog.json                # build_catalog.py 生成的双语展示目录，不用于安装
├── scripts/
│   ├── build_registry.py       # 打包与安装索引生成
│   ├── build_catalog.py        # 展示目录生成与一致性校验
│   ├── catalog_metadata.json   # 展示名称、简介、分类等维护数据
│   ├── check_pr_redlines.py    # PR 静态校验脚本（含空上下文与历史归档保护）
│   └── build_dev_projects_ui.mjs
└── tests/                      # 各插件独立单测、基于宿主 PluginManager 的契约与边界测试
```

---

## 核心约束（静态与运行时校验）

1. **只使用宿主提供的运行时**：受信 Python 代码使用 `python_inproc`；需要硬超时或崩溃隔离时，可在宿主 `1.8.1+` 使用宿主沙箱 `python_process`。升级扩权须复核 `permission_diff` 和新指纹。
2. **只使用公开 SDK（`neko_plugin_sdk 1.5`）**：**严禁**导入任何 `backend.*` 私有模块、非字面量动态 import、裸 HTTP 客户端（`httpx` / `requests` / `aiohttp` / `urllib.request` / `http.client`）以及裸 `subprocess` / `socket.create_connection` / `asyncio.create_subprocess_*`（由 `tests/test_sdk_boundary.py` 通过 AST 强制校验）。
3. **工具强制 `secondary` 与 L2 自动升格**：所有工具必须声明 `"exposure": "secondary"`，全名 `plugin__<plugin-id>__<tool-name>` **≤ 64 字符**；从市场或本地安装的非内置包若声明 `network:outbound*` 或 `network:private`，其 `uses_network: true` 或 `side_effect` 为 `write`/`external_write` 的 `L0`/`L1` 工具会自动升格为 **`L2`**（触发主对话审批）。
4. **受管出站网络（`ctx.http`）**：全部出站请求走 `ctx.http`，按 `outbound` / `private` / `loopback` 三层最小权限放行，内置 DNS Pinning 与 SSRF/元数据拦截。
5. **配置页保持简洁**：默认展开区只放主流程必填项；低频项用 `"x-tier": "advanced"` 或 `"x-collapsed": true`；多模式用 `x-visible-when` / `x-required-when` 动态联动；多选用 `type: "array"` + `items.enum`；不要在表单描述里堆砌长教程。
6. **文档职责分离且插件 `docs/` 禁用 SVG**：开发者文档放插件根目录 `README.md`，用户教程放插件 `docs/`（仅支持 PNG / JPEG / WebP 真实脱敏截图，ASCII 命名，单图 ≤ 1 MiB、总计 ≤ 6 MiB，**禁止 SVG 与占位图**；仓库根 `assets/*.png` 仅由根文档引用，不随插件归档打包）。
7. **不要带入本机路径或私有环境信息**：源码、测试、样例、文档、`catalog_metadata.json` 与配图中严禁出现本机绝对路径、内网地址/代理、内部私有模型名、真实密钥或个人隐私信息。

---

## 清单规范（`plugin.json`）

基础约束：`id` 匹配 `^[a-z0-9][a-z0-9-]{2,47}$` 且与目录名一致；`name`/`description`/`license` ≤ 160 字；`version`/`min_pa_version` 为合法 SemVer（禁预发布前导零）；归档 ≤ 24 MiB、解压 ≤ 48 MiB、文件数 ≤ 4096、禁软链。

### `schema_version`: `"2.0"` vs `"1.0"` 差异

| 维度 | `"2.0"`（Neko `1.4.0+` 推荐） | `"1.0"`（兼容 Neko `1.3.0+`） |
| --- | --- | --- |
| `min_pa_version` | 解析器下限 `≥ 1.4.0`；按所用能力提高版本 | 按所选能力最低版本声明 |
| 摘要与 Dreaming | 声明 `digest`（`daily` / `weekly` / `dreaming`），**禁止与 `briefing` 混写** | 声明 `briefing`（由 `V1BriefingAdapter` 接入 `daily`/`weekly`） |
| 工作台默认隔离 | `workspace.nav.isolation` 默认 **`"sandbox_iframe"`**（可显式 `"trusted_esm"`） | 默认 `"trusted_esm"` |
| 顶层字段变更 | 新增 `optional_capabilities`（条目不得与 `capabilities` 重复）；**移除 `i18n`** | 允许 `i18n` |
| 严格规范字段 | `settings.status_card` 须用 `"mode": "status_panel"`；禁用 `renderer`、`parameters`、`supports_daily`/`supports_weekly` 旧别名 | 兼容上述旧别名 |

### 运行时与升级权限复核

- **`python_inproc`**：宿主从校验后的独立快照加载到独立模块命名空间，不提供 Python 安全沙箱，只用于受信代码。`timeout_sec` 为 `1–120` 秒（默认 `15`）；超时不会强制终止同步线程。运行期连续失败 5 次可熔断为 `degraded`。
- **`python_process`（宿主 `1.8.1+`）**：在 `runtime` 中声明 `type: "python_process"`、`entry`、可选的 `timeout_sec` 和 `max_concurrency`（`1–16`，默认 `4`，超额拒绝）。宿主使用 Bubblewrap 或通过 `NEKO_PLUGIN_SANDBOX_IMAGE` 指定的受信本地 Linux 容器镜像，走标准输入输出上的 JSON-RPC 2.0，不回退到进程内执行。每代进程串行处理调用；超时或协议异常会终止该代，不重放请求。支持工具、事件钩子、设置动作以及 API 型 provider；现有插件不可仅靠改类型迁移，不能假定进程内 SDK 端口都可用。
- **`permission_diff`（宿主 `1.8.1+`）**：升级时以最近一次获批的授权为基准，而非市场预览或尚未启用的版本。若新增工具、事件、域名、进程或宿主接口等授权，插件保持停用；用户须核对差异与当前包的 SHA-256 指纹后重新确认。降权后再次启用会收窄后续比较的基准。

### 能力与最低宿主版本对照表

顶层声明了对应扩展字段时，必须在 `capabilities` 中声明该能力（`runtime_providers` → `runtime_provider`，`bundled_skills` → `skills`）。协议 2.0 覆盖 13 项能力（另保留 `briefing` 供 Manifest 1.0 兼容）。表中的版本是能力引入历史，不替代当前的测试基线：

| 能力 | 清单字段 | 宿主回调 / 入口 | 最低宿主 | 关键限制 |
| --- | --- | --- | --- | --- |
| `tools` | `tools[]` | `invoke_tool(name, args)` | `0.5.0` | 强制 `secondary`；全名 ≤ 64 字；支持 `_ui_view`（单消息 ≤ 2 张） |
| `hooks` | `hooks[]` | `async <handler>(event, data)` | `0.5.0` | 需 `events:subscribe:<pat>`；单插件异步队列 64 |
| `channel` | `channels[]` | `NotificationChannel` | `0.5.0` | `ctx.deliver_with_dedup` 30 天去重、180s 租约 |
| `ui_slots` | `ui_slots[]` | `settings.*` / `workspace.nav` | `0.5.0` / `1.2.0` | `workspace.nav` `isolation` 需 `1.4.0+` |
| `service` | — | `ctx.services.spawn/probe` | `0.6.0` | 需 `process:spawn:<bin>`；看门狗托管，禁凭证进 `argv` |
| `webhooks` | `webhooks[]` | `async <handler>(WebhookRequest)` | `0.8.0` | `POST /api/plugins/<id>/webhooks/<ep>`；`bearer_secret`；≤ 10 MiB / 600 rpm |
| `skills` | `bundled_skills[]` | `skills/*.md` | `0.9.0` | ≤ 4 个、单文件 ≤ 16 KiB；`<id>:<slug>` 只读热加载 |
| `views` | `views[]` | `render_view(id, params, ctx)` | `0.9.0`；`stacked_bars` 需 `1.5.0+` | ≤ 8 个；`declarative`（7 种块）+ `sandbox_html`（≤ 256 KiB 离线 CSP） |
| `briefing` | `briefing` | `build_briefing_section` | `0.9.0` | 旧版周期简报（3.0s 超时）；Manifest 2.0 请改用 `digest` |
| `runtime_provider` | `runtime_providers` | `get_runtime_providers()` | `1.1.0` | 需 `runtime:provider`；1–32 实例；Codex Profile 需 `runtime:codex_profile` |
| `api` | — | `get_api_router() -> APIRouter` | `1.2.0` | 挂载 `/api/plugins/<id>/api/*`；宿主鉴权 + 流式凭证脱敏 |
| `attention` | — | `ctx.attention` + `resolve_attention_decision` | `1.2.0` | 必须与 `attention:publish` 成对声明；4 级语义（另 `analyze` 见宿主文档） |
| `digest` | `digest` | `collect_digest(DigestRequest)` | `1.4.0` | 统一 `daily`/`weekly`/`dreaming`；三层隐私控制 + `dedup_keys` |
| `theme` | `theme` | `static_theme`（无代码入口） | `1.5.0`（包内 CSS） | 仅 Manifest 2.0；`capabilities: ["theme"]`，`permissions: []` |

### 最小权限与三层网络权限表

| 权限 | 注入端口 / 执行机制 | 说明与约束 |
| --- | --- | --- |
| `secrets:own` | `ctx.secrets` / `ctx.secret_vault` | 独立 `0600` 凭证库 + 全局脱敏；含 `x-secret` 或动态密钥必填 |
| `storage:own` | `ctx.data_dir` | 插件专属目录（SQLite、缓存、游标）；写配置推荐 `atomic_write_text` |
| `host:info` | `ctx.host_info` | 读取绑定地址、端口与 `AGENT_TOKEN` 强度（`require_token()`） |
| `http:webhook` | Webhook 路由权限检查 | 必须同时声明 `webhooks` 能力与 `secrets:own` |
| `events:subscribe:<pat>` | Hook 事件路由白名单 | 如 `subtask.*`、`todo.due`、`decision.required`、`dreaming.report_ready` |
| `events:publish:<namespace>.<event>` | `ctx.emit_domain_event` | 1.5.0+；仅可发布本插件命名空间内已授权的事件，不得冒用宿主保留命名空间；走宿主脱敏、限流与防环 |
| `continuation:signal` | `ctx.continuations` | 1.7.0+；来源插件可报告已授权的一次性等待结果或撤回等待；普通提醒用 Attention |
| `process:spawn:<bin>` | `ctx.services` 白名单 | 仅 `service` 能力可用；**严禁**声明 `process:spawn:codex(.exe)` |
| `runtime:provider` / `runtime:codex_profile` | 执行器注册 / `ctx.codex_profiles` | 1.1.0+；Codex 隔离配置须经宿主工厂创建 |
| `runtime:owner` | `ctx.runtime.bind_session_input` / `run_turn` / `list_tasks`；插件回调 `on_task_delivery` | 1.7.0+；同时声明 `runtime:invoke`，按 owner 隔离，宿主核对用户输入并管理任务及审批 |
| `runtime:repository` | `ctx.runtime.inspect_repository` | 1.7.0+；受信进程内插件同时声明 `runtime:invoke`，只读检查用户指定 Git 仓库，远程信息不含凭据 |
| `runtime:codex_history` | `ctx.runtime.codex_history_home` | 1.7.0+；受信进程内插件同时声明 `runtime:invoke`，仅只读查阅用户指定会话，不读取凭据，也不授予发消息权限 |
| `runtime:invoke` / `attention:publish` | `ctx.runtime` / `ctx.attention` | 1.2.0+；复用宿主模型回合 / 发布主会话提醒 |
| `network:outbound` / `network:outbound:<host\|*.domain\|*>` | `ctx.http` 公网层 | 仅 HTTPS；DNS 解析后按校验 IP 直连；通配符 `*.domain` 需 `1.3.0+`；固定目标域名优先精确白名单 |
| `network:private` | `ctx.http` 私网层（`1.3.0+`） | 仅 HTTPS；RFC1918 / CGNAT / ULA；调用须传 `allow_private=True` |
| `network:loopback` | `ctx.http` 回环层（`1.3.0+`） | HTTP/HTTPS 到 `localhost` / `127.0.0.1` / `::1`；须传 `allow_loopback=True` |

---

## 核心接口规范

**项目会话与任务**：插件使用 `owner_binding` 隐藏由宿主注入的项目 ID；服务端仍须校验主体、写入范围和文档修订号。`bind_session_input` 只绑定当前经宿主验证的输入。`on_task_delivery` 以 `delivery_id` 去重，返回当前持久化状态，不等待模型。回执或 Git 评论不授予新权限；只有宿主可为匹配任务恢复原交办。宿主 `1.8.1+` 会审批独立会话内的 L1/L2 操作，L3 不可批准。代码写任务的工作树、仓库/基线资源锁和任务状态归宿主管理，插件不得绕过。

### 1. `neko_plugin_sdk 1.5` 与受管 `ctx.http`

Python 插件入口类继承 `neko_plugin_sdk.PluginBase`，通过 `self.ctx` 使用已授权端口，并可调用 SDK 纯函数（如 `redact`、`redact_secrets`）与辅助函数（如 `atomic_write_text`、`validate_provider_endpoint`）。以下为进程内插件示例：

```python
from neko_plugin_sdk import PluginBase, PluginHttpError


class DemoPlugin(PluginBase):
    async def invoke_tool(self, name: str, args: dict) -> dict:
        if name == "ping_api":
            try:
                resp = await self.ctx.http.get(
                    "https://api.example.com/v1/status",
                    timeout=10.0,
                    max_response_bytes=512 * 1024,
                )
                resp.raise_for_status()
                return {"ok": True, "data": resp.json()}
            except PluginHttpError as exc:
                return {"ok": False, "error": str(exc)}
        return {"ok": False, "error": f"unknown tool: {name}"}
```

**`ctx.http` 限制与安全规则**：

- **限额**：每插件并发信号量 `16`；`request()` 默认 `2 MiB` / 硬上限 `10 MiB`，`stream()` 默认/硬上限 `16 MiB`；超时 `0 < timeout <= 600s`；无 Cookie，不自动读环境变量代理（仅公网目标、调用传 `allow_env_proxy=True` 且用户在宿主机开启该插件代理偏好时生效）。
- **防 SSRF**：拦截云元数据地址（`169.254.0.0/16`、`metadata.google.internal` 等）、链路本地、IPv4-mapped IPv6 与混合网络层 DNS 响应；重定向默认关闭（最多 `5` 跳），禁止跨网络层跳转、HTTPS 降级及跨域重放请求头/请求体。
- **异常层次**：`PluginHttpError` → `PluginHttpPermissionError`（含 `PluginHttpSSRFError`）、`PluginHttpConnectError`、`PluginHttpTimeoutError`、`PluginHttpLimitError`、`PluginHttpStatusError`（错误消息已脱敏，不含上游凭证与原始响应体）。

---

### 2. 统一摘要（`DigestProvider`）与 Dreaming 三层隐私控制

![统一 DigestProvider 与 Dreaming 三层隐私控制](../assets/digest-dreaming-flow.png)

声明 `capabilities: ["digest"]` 与顶层 `digest` 配置（`min_pa_version >= "1.4.0"`），实现 `async def collect_digest(self, request: DigestRequest) -> Sequence[DigestItem] | DigestItem | None`：

| SDK 类型 | 核心字段与限制 |
| --- | --- |
| `DigestRequest` | `scope`（`"daily" \| "weekly" \| "dreaming"`）、`period_key`、`start_date`、`end_date`、`timezone`、`include_facts`、`force_refresh`、`max_items`（默认 3，硬上限 4）、`max_fact_chars`（≤ 320） |
| `DigestItem` | `section_id`、`title`（≤ 80）、`status`（`ok`/`empty`/`stale`/`error`）、`summary`（≤ 320）、`metrics`（≤ 4）、`highlights`（≤ 3）、`alerts`（≤ 3）、`sparkline`（≤ 31）、`detail_view`、`deep_link`（`#...`）、`ask_prompt`、`priority`（0–100）、`dedup_keys`（≤ 64，仅消重同插件 `level="digest"` 提醒）、`facts`（仅 `include_facts=True` 时生成） |
| `DigestFact` | `fact_id`（`^[a-z0-9][a-z0-9_.:-]{0,63}$`，插件+周期内稳定）、`domain`、`text`（清洗后 ≤ 120 字）、`kind`（`metric`/`trend`/`alert`/`milestone`/`blocker`）、`tone`、`sensitivity`（`normal`/`personal`/`sensitive`）、`as_of`、`deep_link`、`dedup_key` |

**采集、缓存与隐私规则**：

- **本地快读与冷却**：`daily`/`weekly` 硬超时 **`3.0s`**，`dreaming` 硬超时 **`4.0s`**；严禁在回调内发起慢速外网同步；未知 `scope` 应立即短路返回 `None`；连续失败 3 次冷却 15 分钟。
- **展示缓存与当期合并**：`daily`/`weekly` 卡片持久化至 `plugin_briefing_sections`（保留 `dedup_keys`、**绝不持久化 `facts`**）；`AttentionDigestSource` 仅在当期合并开放的 `level='digest'` 提醒并按同插件 `dedup_keys`（或 `"*"`）消重，不影响决策卡。
- **Dreaming 三层隐私控制与证据校验**：
  1. **清单敏感度**：`digest.scopes.dreaming` 必须显式声明 `sensitivity` 与 `enabled_by_default`；`sensitive` 强制 `enabled_by_default: false`；有效敏感度取 `max(清单, 事实)`。
  2. **用户偏好**：仅当用户开启 `digest.dreaming_enabled` 时参与采集；`digest.allow_cloud_dreaming` 默认 `false`。
  3. **模型路由与脱敏**：在 SQLite 事务锁外采集并二次核对授权与插件实例身份；`sensitive` 事实默认仅允许 `local` 模型（云端跳过并记录 `plugin_signal_meta.cloud_skipped`）；`personal`/`sensitive` 自动脱敏 URL、邮箱与本机路径。
  4. **预算与事实核验**：总预算 **≤ 1200 字**（优先 `alert`/`blocker`，每插件 ≤ 5 条、≤ 320 字）；`aux_llm` 产出的每条跨领域洞察（≤ 3 条）必须绑定真实 `(plugin_id, fact_id)` 且 `quote` 为清洗后事实文本的**逐字子串**，否则整条丢弃。

<details>
<summary><strong>Manifest 2.0 <code>digest</code> 声明示例</strong></summary>

```json
"schema_version": "2.0",
"min_pa_version": "1.8.2",
"capabilities": ["tools", "digest"],
"digest": {
  "domain": "health",
  "scopes": {
    "daily": {
      "enabled_by_default": true,
      "title": "每日健康总结",
      "icon": "heart-pulse",
      "target_offset_days": -1,
      "supports_history": true,
      "priority": 30,
      "sensitivity": "personal"
    },
    "weekly": { "enabled_by_default": true, "title": "每周健康复盘", "sensitivity": "personal" },
    "dreaming": { "enabled_by_default": false, "sensitivity": "personal", "priority": 30 }
  }
}
```

</details>

---

### 3. 独立工作台隔离与 `HostBridge v1`

![前端工作台隔离与 HostBridge v1 通信时序](../assets/workbench-hostbridge.png)

在 `ui_slots` 中声明 `"slot": "workspace.nav"`（`route_hash` 匹配 `^#[a-z][a-z0-9-]{1,31}$`，禁占 `#plugins`、`#topic`、`#wiki`；编译产物放 `ui/*.js` 与 `ui/*.css`，源码放 `ui_src/` 由打包自动排除）：

| 隔离模式（`isolation`） | 默认适用 | 单文件上限 | 入口签名 | 安全边界 |
| --- | --- | --- | --- | --- |
| **`sandbox_iframe`**（推荐） | Manifest `2.0` 默认 | **`1 MiB`** | `export function createWorkbench(bridge, root, routeHash)`（或 `default`） | `srcDoc` + `sandbox="allow-scripts allow-forms allow-downloads"`（无同源）+ 严格 CSP（`connect-src 'none'`）+ 128-bit 握手 → 私有 `MessageChannel` RPC |
| **`trusted_esm`** | Manifest `1.0` 默认 / `2.0` 显式声明 | **`512 KiB`** | `export function createWorkbench(hostSdk)` 返回 `ComponentType<WorkbenchProps>` | 与宿主同源，接收冻结 `WorkbenchHostSdk({ React, jsxRuntime, ui })` 与同一套 `bridge`；仅适用于高信任官方重型工作台 |

**`HostBridge v1`（`bridgeVersion: "1.0"`）能力接口**（完整类型定义见 [`workbench-bridge.d.ts`](../plugins/neko-plugin-dev-projects/ui_src/workbench-bridge.d.ts)）：

| 命名空间 | 方法 | 作用域与限制 |
| --- | --- | --- |
| `bridge.api` | `fetch(path, init)` / `stream(path, init, onChunk)` | 仅限 `/api/plugins/<id>/api/*`；禁路径穿越与编码绕过；≤ 16 并发、请求体 ≤ 4 MiB、`credentials: "omit"`、`redirect: "error"` |
| `bridge.events` | `subscribe(listener)` | 仅接收本插件 `plugin_event` 及 `sync` / `offline` / `server_restarting` |
| `bridge.storage` | `get` / `set` / `remove` | 独立命名空间 `neko.plugin_ui.<id>`；总配额 **64 KiB、≤ 32 键**；卸载自动清理 |
| `bridge.theme` | `get()` / `subscribe(listener)` | 同步 `theme`、`palette`、`viewport` 与 `--neko-*` CSS 变量，切换主题无闪烁 |
| `bridge.nav` | `getHash` / `setHash` / `openHostRoute` / `subscribe` | `setHash` 限定当前工作台前缀；`openHostRoute` 仅允许 `main_chat` / `wiki` / `plugin_settings` |
| `bridge.ui` | `toast` / `openView` / `copyText` | `toast` 1s 节流；`openView` 仅限本插件已声明 `viewId`（参数 ≤ 8 KiB）；`copyText` ≤ 8 KiB |
| `bridge.chat` | `compose({ text, mode, quote })` | 须来自真实用户交互（`userActivation`）、500ms 节流、草稿 ≤ 1800 字；**仅填入主对话输入框，永不自动发送** |

---

### 4. 其余能力速查

| 能力 | 关键开发约束 |
| --- | --- |
| **`tools`** | 参数为自包含 Draft 2020-12 `object`（禁 `$ref`）；准确标注 `risk_level`（`L0`/`L1`/`L2`）、`uses_network`、`side_effect`；可返回 `_ui_view: {view_id, params}` 由宿主剥离渲染（禁把 HTML 塞入普通字段） |
| **`hooks`** | `event` 不含通配符且须匹配已声明的 `events:subscribe:<pat>`；支持 `filter` 精确键值过滤；回调须幂等轻量，避免阻塞 64 槽异步队列 |
| **`webhooks`** | 仅支持 `POST` 与 `auth: {"type": "bearer_secret", "secret_field": "<x-secret>"}`；`handler` 禁重名生命周期方法；默认 2 MiB / 60 rpm（上限 10 MiB / 600 rpm） |
| **`service`** | 通过 `ctx.services.probe` / `spawn` 启动白名单二进制；凭证仅通过 `secret_env` 注入，严禁拼接进 `argv`；宿主退出自动回收子进程 |
| **`views`** | 优先 `mode: "declarative"`（7 种标准块：`kpi_grid`、`bar_line_chart`、`stacked_bar`、`heatmap_calendar`、`alert_list`、`data_table`、`stacked_bars`）；`stacked_bars`（1.5.0+）为多列堆叠柱状图，不同于横向构成条 `stacked_bar`；看板用 `type: "stacked_bars"`，摘要趋势用 `kind: "stacked_bars"`。`sandbox_html` 须完全离线且禁止外部链接、禁 9 类标签（`meta`/`base`/`iframe`/`frame`/`frameset`/`object`/`embed`/`applet`/`link`）、使用 `--neko-*` 变量、≤ 256 KiB、必带 `fallback_markdown` |
| **`theme`** | 使用 `runtime: {"type": "static_theme"}`，只提供色板与可选的包内 CSS，不声明 Python 入口或权限；安装并确认指纹后可在外观选择器使用 |
| **`skills`** | 位于 `skills/*.md`（单插件 ≤ 4 个、单文件 ≤ 16 KiB），首行带 JSON 注释元数据 `<!-- {"title":..., "trigger":..., "executor":...} -->`；确定性计算交由 `tools`，Skill 只做编排、缺数降级与免责声明 |
| **`runtime_provider`** | 导出 `RuntimeProvider`（`descriptor`/`health_check`/`list_models`/`create_runner`/`aclose`）；`provider_id` 禁撞宿主内置 ID；多实例密钥仅存 `ctx.secret_vault`；Codex 隔离实例必须走 `ctx.codex_profiles.create_adapter(CodexProfileSpec(...))` |
| **`attention`** | `ctx.attention.upsert(item_key, revision=..., level=...)` 严格递增乐观锁；4 级：`badge`（角标）/ `digest`（当期简报展示）/ `followup`（1.5s 合并展示卡，**永不触发主模型**）/ `decision`（跨端决策卡，回调 `resolve_attention_decision` 校验 `expected_revision`）；按批提交事实分析使用 `ctx.attention.analyze` 前须核对宿主版本支持 |
| **`config_schema`** | `x-secret: true` 必须为无 `default`/`enum`/`const` 的 `string` 并配 `secrets:own`；支持 `x-tier`（`primary`/`advanced`）、`x-collapsed`、`x-group`、`x-widget`（`segmented`/`select`/`url`/`textarea`）、`x-enum-labels`、`x-visible-when`、`x-required-when` |
| **`docs/`** | `docs.entry` 指向 `docs/*.md`（单文件 ≤ 256 KiB）；按模式拆分 `topics` 与 `match_config`；每步 ≤ 3 行，仅允许真实脱敏 PNG/JPEG/WebP，严禁 SVG 与占位图 |

**辅助模型路由**：获得用户明确授权后，provider 实例才可设置 `ProviderCapabilities(supports_auxiliary=True)`；默认关闭，支持主对话或子任务不等于获准用于摘要、整理等后台任务。清单只能收紧授权，不能替实例开启。宿主 `1.8.1+` 连续两次快照刷新失败后会抑制探测并跳过该辅助路由 10 分钟，不把故障实例自动加入回退列表。

---

## 接口兼容、通知过滤、幂等与安全规范

### 1. 宿主与跨插件接口兼容

- **向前兼容的增量演进**：事件载荷、工具声明、轮询响应与回调协议在同一主版本内只做增量扩展（新增可选字段并提供合理默认值）；**严禁**重命名或删除既有字段、更改字段类型、在无迁移路径下收紧工具入参，或破坏已发布的回调返回约定。
- **消费端宽容解析**：接收事件载荷、历史存储记录或宿主回调时，必须忽略未知扩展字段，并对缺省字段或旧格式摘要做好回退，避免插件升级或跨插件版本错配时崩溃。
- **跨插件解耦协作（以 `dev-projects` ↔ `forge-collab` 为例）**：
  - 对等插件之间只能通过宿主公开领域事件总线（`events:publish:*` / `events:subscribe:*` 与 `receipt_for` 配对回执）通信，严禁跨插件直接 import 模块或读写对方 `ctx.data_dir`；
  - 请求-回执事件必须携带稳定的关联标识与幂等键，回执处理函数不得再次发布事件（遵循宿主防环约束）；
  - 任何插件不得默认对等插件一定已安装或在线——当对等插件未启用或响应超时时，必须降级为本插件独立可用的体验（如留在本插件收件箱或普通提醒）。
- **宿主可选能力检测**：对于在较新宿主版本引入的可选端口（如 `ctx.attention.analyze`、只读证据预取等），在 `min_pa_version` 覆盖旧宿主时，调用前必须检查能力或方法是否存在并安全回退，不在旧宿主上抛出 `AttributeError`。

### 2. 避免随意新增底层事件、协议或常驻机制

底层事件主题、自定义回调协议、跨进程桥接脚本、后台常驻循环与持久化表都具有“容易加、难删除”的长期兼容成本。**不要为了单个特例新开一层抽象。**

| 涉及类别 | 常见问题 | 优先复用方式 |
| --- | --- | --- |
| **领域事件主题** | `events:publish:*` / `events:subscribe:*` 拆出过多细碎事件 | 复用现有主题并用可选载荷字段区分模式 |
| **上报与回调协议** | 另造自定义通知或回调格式绕开标准端口 | 复用 `ctx.attention`、`ctx.continuations`、`DigestProvider`、`HostBridge v1` |
| **跨进程桥接脚本** | 新增 `*.mjs` stdio 桥、本地监听端口或 `ctx.services` 子进程 | 优先复用公开 SDK 端口与宿主已有运行时能力 |
| **常驻轮询循环** | 同一插件内新增多个 `asyncio.create_task` 定时循环 | 合并进既有单一受锁轮询周期并共享退避状态 |
| **插件本地表与配置** | 新增 SQLite 表、多份衍生缓存或分散的阈值开关 | 复用既有规范化表与统一配置项，明确数据保留上限 |

**确需新增时，须在 PR 中明确以下三点**：① 说明无法复用现有机制的具体原因；② 保持接口严格增量向后兼容；③ 同步实现清理与容量上限、退避限流和关闭恢复逻辑。

### 3. 外部轮询与事件上报：过滤重复、幂等与限流

- **稳定去重键与单调版本**：每次外部轮询、Webhook 接入、领域事件发布、`ctx.deliver_with_dedup`、`ctx.attention.upsert` / `analyze`、`ctx.continuations.signal` 与 `on_task_delivery`（按 `delivery_id`）必须使用确定性去重键与单调递增的 `revision`/游标；重启、重放或重复拉取绝不产生重复卡片、重复分诊或重复计费。
- **先在插件本地过滤**：
  - 在本地先过滤自触发操作、已合入/已关闭事项、未变化的 ETag/哈希、无实质变化的例行抄送以及升级前的历史积压；
  - 将同一对象或仓库的突发变化合并为有限批次，不按单条远端通知逐个塞满宿主分诊队列；
  - 用户明确设为「仅提醒」的关注项严禁悄悄触发模型分诊；
  - 持续投递失败时减少告警频率（同一目标失败达上限后仅提示一次，直至重新投递成功）。
- **限流、退避与有序关闭**：
  - 遵守宿主待处理批次与每小时配额上限；当宿主返回 `False` 拒收时保留本地待发批次，按有界退避策略稍后重试，既不丢数据也不死循环重试；
  - 游标、去重表与待发队列须先持久化写入磁盘再推进；插件停用或宿主关闭时等待在途写入完成，未执行请求退回可恢复状态；
  - 轮询过程使用 `asyncio.Lock` 防止并发重入，并限制单轮状态查询次数。

### 4. 最小权限、凭据保护与外部文本隔离

- **最小权限原则**：只声明插件实际使用的最小能力、事件与网络权限；目标域名固定时优先精确域名白名单（`network:outbound:api.example.com`），避免无依据地申请 `network:outbound:*`、`network:private` 或 `network:loopback`。
- **保护凭据且先脱敏再截断**：
  - 所有 API Token、Webhook 密钥与个人凭证只能存放在 `ctx.secrets` / `ctx.secret_vault`（配 `x-secret: true`），严禁写入普通配置、命令行 `argv`、URL 内嵌凭据、日志、异常文本或传给模型的提示词；
  - 所有外部载荷、错误详情与工具输出在截断、写日志、写库或提交宿主前，**必须先执行 `redact_secrets` / `redact` 脱敏，再按长度截断**。
- **外部文本严格作为不可信数据**：
  - 远端平台的标题、正文、评论、分支名、提交信息与 Webhook 载荷均为不可信外部输入；
  - 上报宿主前须剥离控制字符与高危格式注入、施加严格字节/字符上限（如摘录上限），在结构化载荷中将事实元数据与外部正文明确隔离；
  - **严禁将外部文本直接复制进 `continue_with` 或任何宿主可执行指令参数**。

---

<a name="本地测试与发布闭环"></a>

## 本地测试与发布流程

### 1. 独立单元测试与本地全量检查

每个插件必须在 `tests/` 下维护独立可离线运行的单元测试与契约测试（覆盖核心路径、幂等去重、限流与失败重试、脱敏与外部文本边界、对等插件缺失降级），严禁依赖真实外网、真实凭据或运行中的生产 Neko 实例。

```bash
# Python 3.11 / Node.js 22；CI 验证宿主：Neko v1.8.2（a8da2c199ba2144433c82ca9b55942f5eebd3b06）
export PA_HOST=/path/to/neko-agent
export PERSONAL_AGENT_HOME="$(mktemp -d)"

# 前端工作台构建与 Node UI / stdio 测试
npm ci
npm ci --prefix "$PA_HOST/frontend"
npm run build:ui
npm run test:ui
"$PA_HOST/frontend/node_modules/.bin/playwright" install chromium
npm run test:layout

# 打包一致性、静态检查与全量插件集成测试（含 SDK AST 边界检测）
python3 scripts/build_registry.py --check
python3 scripts/build_catalog.py --check
python3 scripts/check_pr_redlines.py --base-ref origin/main
ruff check plugins scripts tests
pytest -q
```

### 2. SemVer 规则、发布步骤与历史归档保护

> **历史归档不可修改**：`dist/<plugin-id>-<version>.tar.gz` 一经发布即不可变。`scripts/build_registry.py` 会拒绝覆盖内容发生变化的已有归档，**严禁删除或覆写 `dist/` 中的历史版本包**。

**版本号规则（SemVer `MAJOR.MINOR.PATCH`）**：
- **`PATCH`**：向后兼容的缺陷修复、过滤与容错改进、文档与文案修正；
- **`MINOR`**：向后兼容的新工具、可选事件字段、新视图或新能力；
- **`MAJOR`**（以及 `0.x` 阶段的破坏性变更）：配置、事件载荷或工具契约的不兼容调整，必须在 PR 与插件文档中写明迁移步骤并核对 `permission_diff`。

**发布步骤**：
1. **递增版本**：按 SemVer 更新 `plugins/<plugin-id>/plugin.json` 的 `version`（及必要时的 `min_pa_version`），同步更新根 `README.md` 官方插件一览表；如改了工作台源码，先执行 `npm run build:ui`。
2. **生成归档与索引**：运行 `python3 scripts/build_registry.py`（自动排除 `ui_src/`、`node_modules/`、`__pycache__/` 与隐藏目录），再运行 `python3 scripts/build_catalog.py` 更新 `catalog.json`。两者均用 `--check` 复核；展示文案维护在 `scripts/catalog_metadata.json`，新增权限时补齐中英文权限说明。
3. **全量回归**：执行上面的本地校验与测试（含 `check_pr_redlines.py`），确认 `test_sdk_boundary.py` 0 违规。
4. **宿主核验**：在 Neko 插件详情页更新或通过单插件目录/`registry.json` 安装（若开发仓执行过 `npm ci`，本地目录安装请填单个插件目录 `plugins/<plugin-id>`，切勿填含 `node_modules/` 的仓库根目录），核对 SHA-256 与功能正常。

---

## 提 PR 前自查要点

向本仓库提交新增插件、功能升级或协议改动 PR 前，请结合以下五组要点完成自查（与 [`.github/PULL_REQUEST_TEMPLATE.md`](../.github/PULL_REQUEST_TEMPLATE.md) 逐项对应）：

### 1. 宿主版本、接口兼容与清单规范

- **`min_pa_version` 与已发布宿主能力一致**：`plugin.json` 中声明的所有 `capabilities`、`permissions`、事件模式、SDK 接口与宿主回调，必须在 `min_pa_version` 对应的**已发布**宿主版本中真实存在。**严禁**超前声明宿主尚未合入或未升级 `VERSION` 的新权限与新特性（跨仓联动须先在 `neko-agent` 定稿合入并升级宿主版本，再提交插件仓 PR）。
- **接口向前兼容与公开协作**：事件载荷、工具 Schema 与回调协议保持增量兼容；跨插件仅通过公开事件总线协作，且对等插件缺失时可安全降级。
- **最小权限与工具命名约束**：仅声明插件真实使用的最小能力与最小权限集合（拒绝无依据的通配符放权）；所有对话工具强制声明 `"exposure": "secondary"`，且全名 `plugin__<plugin-id>__<tool-name>` 严格 **≤ 64 字符**。

### 2. 谨慎新增底层机制、通知过滤与幂等

- **避免随意新增底层机制**：不随意新增领域事件主题、自定义回调协议、跨进程桥接脚本、常驻轮询循环或冗余表/快照；确需新增已在 PR 中说明无法复用的原因，并明确留存清理与兼容边界。
- **幂等去重、限流与本地过滤**：外部轮询、Webhook、事件上报与任务回执均使用稳定去重键与单调版本/游标；先在本地过滤无效或重复通知并分批合并；遭宿主限流时保留退避重试，关闭时等待在途写入完成。

### 3. 事件总线、进程安全与凭据保护

- **严禁破坏事件防环因果链**：插件内**严禁**通过创建空 `contextvars.Context()`（例如 `contextvars.Context().run(...)`）等方式清空或重置上下文，以绕过宿主事件总线的因果链与防环保护。
- **严守 SDK 与进程/数据边界**：所有宿主交互必须通过 `neko_plugin_sdk` 公开端口完成，**严禁**导入 `backend.*`、裸用 HTTP 客户端、私自拉起阻塞或不受托管的子进程（白名单二进制仅可通过 `ctx.services` 启动），亦**严禁**绕过宿主授权直接读写宿主或其他外部应用的敏感数据库、密钥库或越权目录。
- **凭据保护与外部文本隔离**：密钥仅存 `ctx.secrets`/`ctx.secret_vault` 且绝不进入日志、URL 或提示词；外部载荷与输出先脱敏再截断；外部文本按不可信数据清洗限长，绝不复制到 `continue_with` 等指令字段。

### 4. 独立测试、SemVer 与 `dist/` 历史包不可变

- **每插件独立离线单测**：新增或修改逻辑在 `tests/` 中有对应的离线单元测试与契约测试，不依赖外网、真实凭据或运行中的 Neko 实例。
- **遵循 SemVer 且四处版本一致**：按 SemVer 递增版本，仓库根 `README.md`、`plugins/<plugin-id>/plugin.json`、`registry.json` 与 `catalog.json` 中的插件版本及最低宿主版本一致（通过脚本重新生成，不手工修补生成文件）。
- **`dist/` 只保留正式发布归档**：历史版本 `.tar.gz` 一经发布即不可删除或覆写；同时**严禁在 `dist/` 中混入 PR 迭代期未发布的临时 `.tar.gz` 压缩包**。
- **本地检查全部通过**：提交前通过归档与目录 `--check`、`check_pr_redlines.py --base-ref origin/main`、`ruff`、`pytest`（含 `test_sdk_boundary.py`）；若改动前端工作台，同步通过 `build:ui`、`test:ui` 与 `test:layout`。

### 5. 配置页、文档与公开仓库规范

- **配置页保持简洁**：默认展开区只保留主流程必填项，低频与进阶参数折叠进 `advanced` / `x-collapsed`；不要在表单 `description` 或辅助文案中堆砌长篇教程、大段 JSON 示例或源码。
- **文档分离、配图合规、不带入本机信息**：用户图文教程放在 `plugins/<plugin-id>/docs/`，开发者说明放在 `plugins/<plugin-id>/README.md`；**严禁**提交本机绝对路径、内网地址/代理、内部私有模型名、真实密钥、占位图、SVG 或未脱敏隐私截图；配图须为 ASCII 文件名且单图 ≤ 1 MiB、单插件总计 ≤ 6 MiB。

### 提 PR 前快速自查清单

- [ ] `min_pa_version` 与已发布宿主版本的真实能力一致，事件/工具/回调接口保持向前兼容，跨插件仅走公开事件总线且可安全降级。
- [ ] 清单坚持最小权限原则，工具全部为 `"exposure": "secondary"` 且全名 ≤ 64 字符。
- [ ] 未随意新增底层事件、桥接协议、常驻循环或冗余表（确需新增已说明无法复用的原因及清理与兼容边界）。
- [ ] 轮询与事件上报具备幂等去重、本地过滤、分批限流与有序关闭，未清空 `contextvars.Context()` 绕过防环。
- [ ] 严守 `neko_plugin_sdk` 边界，凭据不泄露，输出先脱敏再截断，外部文本严格隔离不进入指令字段。
- [ ] 每插件有独立离线测试，按 SemVer 递增且四处版本一致，`dist/` 无历史修改、无 PR 临时包，全部本地检查通过。
- [ ] 配置页简洁，文档职责分离，无本机路径、内网代理或私有模型名，无占位图或 SVG，配图合规。
