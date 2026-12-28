# Neko 1.4.0 插件开发规范与协议手册（Protocol v2.0）

[← 返回仓库首页](../README.md)

本文档为 **[Neko](https://github.com/Browallia/neko-agent) 1.4.0（Protocol v2.0 / `neko_plugin_sdk 1.4`）** 的完整插件开发协议、权限模型、安全红线与发布规范，面向插件开发者与 AI Coding Agent。

协议核心原则为 **「主会话轻量、端口授权、按需隔离」**：进程内零新增常驻子进程、工具强制 `secondary`、唯一公开 SDK 边界、统一摘要/Dreaming 隐私门禁与沙箱工作台默认隔离。

## 目录

- [仓库目录布局](#仓库目录布局)
- [六条工程红线（静态 + 运行时强制）](#六条工程红线静态--运行时强制)
- [清单契约（`plugin.json`）](#清单契约pluginjson)
  - [`schema_version`: `"2.0"` vs `"1.0"` 差异](#schema_version-20-vs-10-差异)
  - [能力与最低宿主版本矩阵](#能力与最低宿主版本矩阵)
  - [最小权限与三层网络权限表](#最小权限与三层网络权限表)
- [核心接口规范](#核心接口规范)
  - [1. `neko_plugin_sdk 1.4` 与受管 `ctx.http`](#1-neko_plugin_sdk-14-与受管-ctxhttp)
  - [2. 统一摘要（`DigestProvider`）与 Dreaming 三层隐私门禁](#2-统一摘要digestprovider与-dreaming-三层隐私门禁)
  - [3. 独立工作台隔离与 `HostBridge v1`](#3-独立工作台隔离与-hostbridge-v1)
  - [4. 其余能力速查规范](#4-其余能力速查规范)
- [本地测试与发布闭环](#本地测试与发布闭环)
- [PR 红线与提 PR 前自我评审清单](#pr-红线与提-pr-前自我评审清单)

---

## 仓库目录布局

```text
neko-plugins/
├── README.md                   # 仓库首页（用户安装、官方插件一览、极简入门与 AI Prompt）
├── docs/
│   └── DEVELOPMENT.md          # 本文档：完整插件开发协议与规范手册
├── assets/                     # 根 README 与 DEVELOPMENT.md 使用的 2× PNG 架构图（不打包进任何插件）
├── plugins/<plugin-id>/        # 目录名必须与 plugin.json 的 id 一致
│   ├── plugin.json             # 清单（契约、能力、权限、config_schema）
│   ├── plugin.py               # 入口（继承 neko_plugin_sdk.PluginBase）
│   ├── LICENSE / README.md     # 独立许可证与开发者文档
│   ├── skills/*.md             # 可选：插件 Skill（≤ 4 个，单文件 ≤ 16 KiB）
│   ├── ui/ & ui_src/           # 可选：工作台产物（ui_src/ 打包自动排除）
│   └── docs/                   # 推荐：用户图文教程（仅 PNG/JPEG/WebP）
├── dist/ & registry.json       # scripts/build_registry.py 生成的归档与索引
├── scripts/                    # build_registry.py 与前端构建脚本
└── tests/                      # 基于宿主 PluginManager 的契约与边界测试
```

---

## 六条工程红线（静态 + 运行时强制）

1. **进程内轻量运行（`python_inproc`）**：宿主复制独立快照并在独立模块命名空间加载；`timeout_sec` 限定 `1–120` 秒（默认 `15`）；运行期连续失败 **`FAILURE_LIMIT = 5`** 次自动熔断为 `degraded`。
2. **唯一公开 SDK（`neko_plugin_sdk 1.4`）**：**严禁**导入任何 `backend.*` 私有模块、非字面量动态 import、裸 HTTP 客户端（`httpx` / `requests` / `aiohttp` / `urllib.request` / `http.client`）以及裸 `socket.create_connection` / `asyncio.create_subprocess_exec`（由 `tests/test_sdk_boundary.py` AST 强校验）。
3. **工具强制 `secondary` 与 L2 自动升格**：所有工具必须声明 `"exposure": "secondary"`，全名 `plugin__<plugin-id>__<tool-name>` **≤ 64 字符**；从市场/本地安装的非内置包若声明 `network:outbound*` 或 `network:private`，其 `uses_network: true` 或 `side_effect` 为 `write`/`external_write` 的 `L0`/`L1` 工具自动升格为 **`L2`**（触发主聊审批）。
4. **受管出站网络（`ctx.http`）**：全部外呼走 `ctx.http`，按 `outbound` / `private` / `loopback` 三层最小权限放行，内置 DNS Pinning 与 SSRF/元数据硬拦截。
5. **配置页极简**：默认展开区只放主路径必填项；低频项用 `"x-tier": "advanced"` 或 `"x-collapsed": true`；多模式用 `x-visible-when` / `x-required-when` 动态联动；多选用 `type: "array"` + `items.enum`；禁止往表单描述塞长教程。
6. **文档职责分离且插件 `docs/` 禁 SVG**：开发者文档放插件根目录 `README.md`，用户教程放插件 `docs/`（仅支持 PNG / JPEG / WebP 真实脱敏截图，ASCII 命名，单图 ≤ 1 MiB、总计 ≤ 6 MiB，**禁止 SVG 与占位图**；仓库根 `assets/*.png` 仅由根文档引用，不随插件归档打包）。

---

## 清单契约（`plugin.json`）

基础约束：`id` 匹配 `^[a-z0-9][a-z0-9-]{2,47}$` 且与目录名一致；`name`/`description`/`license` ≤ 160 字；`version`/`min_pa_version` 为合法 SemVer（禁预发布前导零）；归档 ≤ 24 MiB、解压 ≤ 48 MiB、文件数 ≤ 4096、禁软链。

### `schema_version`: `"2.0"` vs `"1.0"` 差异

| 维度 | `"2.0"`（Neko `1.4.0+` 推荐） | `"1.0"`（兼容 Neko `1.3.0+`） |
| --- | --- | --- |
| `min_pa_version` | 强制 `≥ 1.4.0` | 按所选能力最低版本声明 |
| 摘要与 Dreaming | 声明 `digest`（`daily` / `weekly` / `dreaming`），**禁止与 `briefing` 混写** | 声明 `briefing`（由 `V1BriefingAdapter` 接入 `daily`/`weekly`） |
| 工作台默认隔离 | `workspace.nav.isolation` 默认 **`"sandbox_iframe"`**（可显式 `"trusted_esm"`） | 默认 `"trusted_esm"` |
| 顶层字段变更 | 新增 `optional_capabilities`（与 `capabilities` 互斥）；**移除 `i18n`** | 允许 `i18n` |
| 严格规范字段 | `settings.status_card` 须用 `"mode": "status_panel"`；禁用 `renderer`、`parameters`、`supports_daily`/`supports_weekly` 旧别名 | 兼容上述旧别名 |

### 能力与最低宿主版本矩阵

顶层声明了对应扩展字段时，必须在 `capabilities` 中声明该能力（`runtime_providers` → `runtime_provider`，`bundled_skills` → `skills`）。协议 2.0 覆盖 12 项核心能力（另保留 `briefing` 供 Manifest 1.0 兼容）：

| 能力 | 清单字段 | 宿主回调 / 入口 | 最低宿主 | 关键限制 |
| --- | --- | --- | --- | --- |
| `tools` | `tools[]` | `invoke_tool(name, args)` | `0.5.0` | 强制 `secondary`；全名 ≤ 64 字；支持 `_ui_view`（单消息 ≤ 2 张） |
| `hooks` | `hooks[]` | `async <handler>(event, data)` | `0.5.0` | 需 `events:subscribe:<pat>`；单插件异步队列 64 |
| `channel` | `channels[]` | `NotificationChannel` | `0.5.0` | `ctx.deliver_with_dedup` 30 天去重、180s 租约 |
| `ui_slots` | `ui_slots[]` | `settings.*` / `workspace.nav` | `0.5.0` / `1.2.0` | `workspace.nav` `isolation` 需 `1.4.0+` |
| `service` | — | `ctx.services.spawn/probe` | `0.6.0` | 需 `process:spawn:<bin>`；看门狗托管，禁凭证进 `argv` |
| `webhooks` | `webhooks[]` | `async <handler>(WebhookRequest)` | `0.8.0` | `POST /api/plugins/<id>/webhooks/<ep>`；`bearer_secret`；≤ 10 MiB / 600 rpm |
| `skills` | `bundled_skills[]` | `skills/*.md` | `0.9.0` | ≤ 4 个、单文件 ≤ 16 KiB；`<id>:<slug>` 只读热加载 |
| `views` | `views[]` | `render_view(id, params, ctx)` | `0.9.0` | ≤ 8 个；`declarative`（6 块）+ `sandbox_html`（≤ 256 KiB 离线 CSP） |
| `briefing` | `briefing` | `build_briefing_section` | `0.9.0` | 旧版周期简报（3.0s 超时）；Manifest 2.0 请改用 `digest` |
| `runtime_provider` | `runtime_providers` | `get_runtime_providers()` | `1.1.0` | 需 `runtime:provider`；1–32 实例；Codex Profile 需 `runtime:codex_profile` |
| `api` | — | `get_api_router() -> APIRouter` | `1.2.0` | 挂载 `/api/plugins/<id>/api/*`；宿主鉴权 + 流式凭证脱敏 |
| `attention` | — | `ctx.attention` + `resolve_attention_decision` | `1.2.0` | 必须与 `attention:publish` 成对声明；4 级语义 |
| `digest` | `digest` | `collect_digest(DigestRequest)` | `1.4.0` | 统一 `daily`/`weekly`/`dreaming`；三层隐私门禁 + `dedup_keys` |

### 最小权限与三层网络权限表

| 权限 | 注入端口 / 执行机制 | 说明与约束 |
| --- | --- | --- |
| `secrets:own` | `ctx.secrets` / `ctx.secret_vault` | 独立 `0600` 凭证库 + 全局脱敏；含 `x-secret` 或动态密钥必填 |
| `storage:own` | `ctx.data_dir` | 插件专属目录（SQLite、缓存、游标）；写配置推荐 `atomic_write_text` |
| `host:info` | `ctx.host_info` | 读取绑定地址、端口与 `AGENT_TOKEN` 强度（`require_token()`） |
| `http:webhook` | Webhook 路由门禁 | 必须同时声明 `webhooks` 能力与 `secrets:own` |
| `events:subscribe:<pat>` | Hook 事件路由白名单 | 如 `subtask.*`、`todo.due`、`decision.required`、`dreaming.report_ready` |
| `process:spawn:<bin>` | `ctx.services` 白名单 | 仅 `service` 能力可用；**严禁**声明 `process:spawn:codex(.exe)` |
| `runtime:provider` / `runtime:codex_profile` | 执行器注册 / `ctx.codex_profiles` | 1.1.0+；Codex 隔离配置须经宿主工厂创建 |
| `runtime:invoke` / `attention:publish` | `ctx.runtime` / `ctx.attention` | 1.2.0+；复用宿主模型回合 / 发布主会话提醒 |
| `network:outbound` / `network:outbound:<host\|*.domain\|*>` | `ctx.http` 公网层 | 仅 HTTPS；DNS 解析后按校验 IP 直连；通配符 `*.domain` 需 `1.3.0+` |
| `network:private` | `ctx.http` 私网层（`1.3.0+`） | 仅 HTTPS；RFC1918 / CGNAT / ULA；调用须传 `allow_private=True` |
| `network:loopback` | `ctx.http` 回环层（`1.3.0+`） | HTTP/HTTPS 到 `localhost` / `127.0.0.1` / `::1`；须传 `allow_loopback=True` |

---

## 核心接口规范

### 1. `neko_plugin_sdk 1.4` 与受管 `ctx.http`

所有插件入口类继承 `neko_plugin_sdk.PluginBase`，通过 `self.ctx` 使用已授权端口与纯函数（`redact`、`redact_secrets`、`atomic_write_text`、`validate_provider_endpoint` 等）：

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

**`ctx.http` 硬约束**：

- **限额**：每插件并发信号量 `16`；`request()` 默认 `2 MiB` / 硬上限 `10 MiB`，`stream()` 默认/硬上限 `16 MiB`；超时 `0 < timeout <= 600s`；无 Cookie，不自动读环境变量代理（仅公网目标、调用传 `allow_env_proxy=True` 且用户在宿主机开启该插件代理偏好时生效）。
- **防 SSRF**：硬拦截云元数据地址（`169.254.0.0/16`、`metadata.google.internal` 等）、链路本地、IPv4-mapped IPv6 与混合网络层 DNS 响应；重定向默认关闭（最多 `5` 跳），禁止跨网络层跳转、HTTPS 降级及跨域重放请求头/请求体。
- **异常层次**：`PluginHttpError` → `PluginHttpPermissionError`（含 `PluginHttpSSRFError`）、`PluginHttpConnectError`、`PluginHttpTimeoutError`、`PluginHttpLimitError`、`PluginHttpStatusError`（错误消息已脱敏，不含上游凭证与原始响应体）。

---

### 2. 统一摘要（`DigestProvider`）与 Dreaming 三层隐私门禁

![统一 DigestProvider 与 Dreaming 三层隐私门禁](../assets/digest-dreaming-flow.png)

声明 `capabilities: ["digest"]` 与顶层 `digest` 配置（`min_pa_version >= "1.4.0"`），实现 `async def collect_digest(self, request: DigestRequest) -> Sequence[DigestItem] | DigestItem | None`：

| SDK 类型 | 核心字段与硬约束 |
| --- | --- |
| `DigestRequest` | `scope`（`"daily" \| "weekly" \| "dreaming"`）、`period_key`、`start_date`、`end_date`、`timezone`、`include_facts`、`force_refresh`、`max_items`（默认 3，硬上限 4）、`max_fact_chars`（≤ 320） |
| `DigestItem` | `section_id`、`title`（≤ 80）、`status`（`ok`/`empty`/`stale`/`error`）、`summary`（≤ 320）、`metrics`（≤ 4）、`highlights`（≤ 3）、`alerts`（≤ 3）、`sparkline`（≤ 31）、`detail_view`、`deep_link`（`#...`）、`ask_prompt`、`priority`（0–100）、`dedup_keys`（≤ 64，仅消重同插件 `level="digest"` 提醒）、`facts`（仅 `include_facts=True` 时生成） |
| `DigestFact` | `fact_id`（`^[a-z0-9][a-z0-9_.:-]{0,63}$`，插件+周期内稳定）、`domain`、`text`（清洗后 ≤ 120 字）、`kind`（`metric`/`trend`/`alert`/`milestone`/`blocker`）、`tone`、`sensitivity`（`normal`/`personal`/`sensitive`）、`as_of`、`deep_link`、`dedup_key` |

**采集、缓存与隐私规则**：

- **本地快读与冷却**：`daily`/`weekly` 硬超时 **`3.0s`**，`dreaming` 硬超时 **`4.0s`**；严禁在回调内发起慢速外网同步；未知 `scope` 应立即短路返回 `None`；连续失败 3 次冷却 15 分钟。
- **展示缓存与当期投影**：`daily`/`weekly` 卡片持久化至 `plugin_briefing_sections`（保留 `dedup_keys`、**绝不落盘 `facts`**）；`AttentionDigestSource` 仅在当期合并开放的 `level='digest'` 提醒并按同插件 `dedup_keys`（或 `"*"`）消重，不影响决策卡。
- **Dreaming 三层隐私门禁与证据校验**：
  1. **清单敏感度**：`digest.scopes.dreaming` 必须显式声明 `sensitivity` 与 `enabled_by_default`；`sensitive` 强制 `enabled_by_default: false`；有效敏感度取 `max(清单, 事实)`。
  2. **用户偏好**：仅当用户开启 `digest.dreaming_enabled` 时参与采集；`digest.allow_cloud_dreaming` 默认 `false`。
  3. **模型路由与脱敏**：在 SQLite 事务锁外采集并二次核对授权与插件实例身份；`sensitive` 事实默认仅允许 `local` 模型（云端跳过并记录 `plugin_signal_meta.cloud_skipped`）；`personal`/`sensitive` 自动脱敏 URL、邮箱与本机路径。
  4. **预算与反幻觉**：总预算 **≤ 1200 字**（优先 `alert`/`blocker`，每插件 ≤ 5 条、≤ 320 字）；`aux_llm` 产出的每条跨领域洞察（≤ 3 条）必须绑定真实 `(plugin_id, fact_id)` 且 `quote` 为清洗后事实文本的**逐字子串**，否则整条丢弃。

<details>
<summary><strong>Manifest 2.0 <code>digest</code> 声明示例</strong></summary>

```json
"schema_version": "2.0",
"min_pa_version": "1.4.0",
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

**`HostBridge v1`（`bridgeVersion: "1.0"`）能力契约**（完整类型定义见 [`workbench-bridge.d.ts`](../plugins/neko-plugin-dev-projects/ui_src/workbench-bridge.d.ts)）：

| 命名空间 | 方法 | 作用域与硬限制 |
| --- | --- | --- |
| `bridge.api` | `fetch(path, init)` / `stream(path, init, onChunk)` | 仅限 `/api/plugins/<id>/api/*`；禁路径穿越与编码绕过；≤ 16 并发、请求体 ≤ 4 MiB、`credentials: "omit"`、`redirect: "error"` |
| `bridge.events` | `subscribe(listener)` | 仅接收本插件 `plugin_event` 及 `sync` / `offline` / `server_restarting` |
| `bridge.storage` | `get` / `set` / `remove` | 独立命名空间 `neko.plugin_ui.<id>`；总配额 **64 KiB、≤ 32 键**；卸载自动清理 |
| `bridge.theme` | `get()` / `subscribe(listener)` | 同步 `theme`、`palette`、`viewport` 与 `--neko-*` CSS 变量，切换主题无闪烁 |
| `bridge.nav` | `getHash` / `setHash` / `openHostRoute` / `subscribe` | `setHash` 限定当前工作台前缀；`openHostRoute` 仅允许 `main_chat` / `wiki` / `plugin_settings` |
| `bridge.ui` | `toast` / `openView` / `copyText` | `toast` 1s 节流；`openView` 仅限本插件已声明 `viewId`（参数 ≤ 8 KiB）；`copyText` ≤ 8 KiB |
| `bridge.chat` | `compose({ text, mode, quote })` | 须来自真实用户交互（`userActivation`）、500ms 节流、草稿 ≤ 1800 字；**仅暂存主聊输入框，永不自动发送** |

---

### 4. 其余能力速查规范

| 能力 | 关键开发约束 |
| --- | --- |
| **`tools`** | 参数为自包含 Draft 2020-12 `object`（禁 `$ref`）；准确标注 `risk_level`（`L0`/`L1`/`L2`）、`uses_network`、`side_effect`；可返回 `_ui_view: {view_id, params}` 由宿主剥离渲染（禁把 HTML 塞入普通字段） |
| **`hooks`** | `event` 不含通配符且须匹配已声明的 `events:subscribe:<pat>`；支持 `filter` 精确键值过滤；回调须幂等轻量，避免阻塞 64 槽异步队列 |
| **`webhooks`** | 仅支持 `POST` 与 `auth: {"type": "bearer_secret", "secret_field": "<x-secret>"}`；`handler` 禁重名生命周期方法；默认 2 MiB / 60 rpm（上限 10 MiB / 600 rpm） |
| **`service`** | 通过 `ctx.services.probe` / `spawn` 启动白名单二进制；凭证仅通过 `secret_env` 注入，严禁拼接进 `argv`；宿主退出自动回收子进程 |
| **`views`** | 优先 `mode: "declarative"`（6 种标准块：`kpi_grid`、`bar_line_chart`、`stacked_bar`、`heatmap_calendar`、`alert_list`、`data_table`）；`sandbox_html` 须严格离线零外链、禁 9 类标签（`meta`/`base`/`iframe`/`frame`/`frameset`/`object`/`embed`/`applet`/`link`）、使用 `--neko-*` 变量、≤ 256 KiB、必带 `fallback_markdown` |
| **`skills`** | 位于 `skills/*.md`（单插件 ≤ 4 个、单文件 ≤ 16 KiB），首行带 JSON 注释元数据 `<!-- {"title":..., "trigger":..., "executor":...} -->`；确定性计算交由 `tools`，Skill 只做编排、缺数降级与免责声明 |
| **`runtime_provider`** | 导出 `RuntimeProvider`（`descriptor`/`health_check`/`list_models`/`create_runner`/`aclose`）；`provider_id` 禁撞宿主内置 ID；多实例密钥仅存 `ctx.secret_vault`；Codex 隔离实例必须走 `ctx.codex_profiles.create_adapter(CodexProfileSpec(...))` |
| **`attention`** | `ctx.attention.upsert(item_key, revision=..., level=...)` 严格递增乐观锁；4 级：`badge`（角标）/ `digest`（当期简报投影）/ `followup`（1.5s 合并展示卡，**永不触发主模型**）/ `decision`（跨端决策卡，回调 `resolve_attention_decision` 校验 `expected_revision`） |
| **`config_schema`** | `x-secret: true` 必须为无 `default`/`enum`/`const` 的 `string` 并配 `secrets:own`；支持 `x-tier`（`primary`/`advanced`）、`x-collapsed`、`x-group`、`x-widget`（`segmented`/`select`/`url`/`textarea`）、`x-enum-labels`、`x-visible-when`、`x-required-when` |
| **`docs/`** | `docs.entry` 指向 `docs/*.md`（单文件 ≤ 256 KiB）；按模式拆分 `topics` 与 `match_config`；每步 ≤ 3 行，仅允许真实脱敏 PNG/JPEG/WebP，严禁 SVG 与占位图 |

---

## 本地测试与发布闭环

### 1. 本地检查与测试

```bash
export PA_HOST=/path/to/neko-agent   # 指向已安装依赖的 Neko 1.4.0+ 宿主仓库

# 前端工作台构建与 Node UI / stdio 测试
npm ci
npm run build:ui
npm run test:ui
# 使用主仓的 Playwright 和本机 Chrome。可选 NEKO_PREVIEW_DIR 指向已有目录，保存桌面和手机截图
PLAYWRIGHT_CHANNEL=chrome npm run test:layout

# 打包一致性、静态规范与全量插件集成测试（含 SDK AST 边界检测）
python3 scripts/build_registry.py --check
python3 scripts/build_catalog.py --check
"$PA_HOST/.venv/bin/ruff" check plugins scripts tests
"$PA_HOST/.venv/bin/pytest" -q
```

改动提醒、摘要或图表时，用同一组数据对照主会话和插件页。提醒说清变化和是否要处理，概览保留现状，明细按需展开。状态要能追溯到记录，缺失值不能当作零或成功。可参考 `tests/summary-layout.browser.mts`，用真实组件补充普通数据、异常数据、长文本和空值样例。自动检查链接、交互和溢出，发布前再看截图核对层次、单位、图例和可读性。

### 2. 发布步骤与历史归档保护红线

> **历史归档保护红线**：`dist/<plugin-id>-<version>.tar.gz` 一经发布即不可变。`scripts/build_registry.py` 会拒绝覆盖内容变化的已有归档，**严禁删除或覆写 `dist/` 中的历史版本包**。

1. **递增版本**：修改 `plugins/<plugin-id>/plugin.json` 的 `version`（SemVer）；如改了工作台源码，先执行 `npm run build:ui`。
2. **生成归档与索引**：运行 `python3 scripts/build_registry.py`（自动排除 `ui_src/`、`node_modules/`、`__pycache__/` 与隐藏目录），再运行 `python3 scripts/build_catalog.py` 更新展示目录。两者均用 `--check` 复核；新增权限时补齐中英文权限说明。
3. **全量回归**：跑通 `ruff`、`pytest`、`npm run test:ui` 与 `npm run test:layout`，确认 `test_sdk_boundary.py` 0 违规。
4. **宿主核验**：在 Neko 插件详情页更新或通过单插件目录/`registry.json` 安装（若开发仓执行过 `npm ci`，本地目录安装请填单个插件目录 `plugins/<plugin-id>`，切勿填含 `node_modules/` 的仓库根目录），核对 SHA-256 与功能正常。

---

## PR 红线与提 PR 前自我评审清单

向本仓库提交新增插件、功能升级或协议改动 PR 前，请结合以下四条硬红线完成一次完整自我评审（并与 [`.github/PULL_REQUEST_TEMPLATE.md`](../.github/PULL_REQUEST_TEMPLATE.md) 逐项对应）：

### 1. 宿主版本与清单红线

- **`min_pa_version` 与已发布宿主能力严格对齐**：`plugin.json` 中声明的所有 `capabilities`、`permissions`、事件模式、SDK 接口与宿主回调，必须在 `min_pa_version` 对应的**已发布**宿主版本中真实存在。**严禁**超前声明宿主尚未合入或未升 `VERSION` 的新权限与新特性（跨仓联动须先在 `neko-agent` 定稿合入并升级宿主版本，再提交插件仓 PR）。
- **最小权限与工具命名约束**：仅声明插件真实使用的最小能力与最小权限集合（拒绝无依据的通配符放权）；所有对话工具强制声明 `"exposure": "secondary"`，且全名 `plugin__<plugin-id>__<tool-name>` 严格 **≤ 64 字符**。

### 2. 事件总线与进程安全红线

- **严禁破坏事件防环因果链**：插件内**严禁**通过创建空 `contextvars.Context()`（例如 `contextvars.Context().run(...)`）等方式清空或重置上下文，以绕过宿主事件总线的因果链与防环保护。
- **严守 SDK 与进程/数据边界**：所有宿主交互必须通过 `neko_plugin_sdk` 公开端口完成，**严禁**导入 `backend.*`、裸用 HTTP 客户端、私自拉起阻塞或不受托管的子进程（白名单二进制仅可通过 `ctx.services` 启动），亦**严禁**绕过宿主授权直接读写宿主或其他外部应用的敏感数据库、密钥库或越权目录。

### 3. 打包与 `dist/` 不可变纪律

- **三处版本号严格一致**：仓库根 `README.md`（官方插件一览表）、`plugins/<plugin-id>/plugin.json`、`registry.json` 三处的 `version` 与 `min_pa_version` 必须完全一致。
- **`dist/` 仅保留正式发布归档**：历史版本 `.tar.gz` 一经发布即不可删除或覆写；同时**严禁在 `dist/` 中混入 PR 迭代期未发布的中间 `.tar.gz` 废包**（同一 PR 反复修订时应保持单一目标版本，合入前清理掉迭代期残余的中间版本归档）。
- **全绿验证门禁**：每次改动提交前，必须本地完整通过 `python3 scripts/build_registry.py`（及 `--check`）、`ruff check plugins scripts tests` 与 `pytest -q`（含 `tests/test_sdk_boundary.py`）；若改动前端工作台，同步通过 `npm run build:ui` 与 `npm run test:ui`。

### 4. 配置页与文档纪律

- **配置页保持极简**：默认展开区只保留主路径必填项，低频与进阶参数折叠进 `advanced` / `x-collapsed`；禁止在表单 `description` 或辅助文案中堆砌长篇教程、大段 JSON 示例或源码。
- **文档分离与配图合规**：用户图文教程放在 `plugins/<plugin-id>/docs/`，开发者接入与维护说明放在 `plugins/<plugin-id>/README.md`；**严禁**携带占位图、SVG 或未脱敏隐私截图上架，配图必须使用 ASCII 文件名且满足体积限制（单图 ≤ 1 MiB、单插件配图总计 ≤ 6 MiB）。

### 提 PR 前快速自审清单

- [ ] `min_pa_version` 与已发布宿主版本真实能力对齐，未提前声明未发布权限或宿主接口。
- [ ] 清单坚持最小权限原则，工具全部为 `"exposure": "secondary"` 且全名 ≤ 64 字符。
- [ ] 未清空 `contextvars.Context()` 绕过事件防环，未越过 SDK 边界私拉阻塞子进程或读写敏感外部库。
- [ ] `README.md`、`plugin.json`、`registry.json` 三处版本号一致，`dist/` 无历史篡改、无 PR 中间废包。
- [ ] `scripts/build_registry.py --check`、`scripts/build_catalog.py --check`、`ruff`、`pytest`（及前端 `build:ui`/`test:ui`）全部通过。
- [ ] 配置页极简无长教程/源码；用户教程与开发文档分离，无占位图/SVG，配图满足 ASCII 命名与体积限制。
