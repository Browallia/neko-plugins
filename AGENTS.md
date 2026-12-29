# AGENTS.md — Neko 官方插件仓库（`neko-plugins`）开发指南

本仓库维护 **[Neko](https://github.com/Browallia/neko-agent)** 的官方开源插件、发布索引（`registry.json`）与双语展示目录（`catalog.json`）。开始规划或修改代码前请先通读本文件；完整贡献流程见 [`CONTRIBUTING.md`](CONTRIBUTING.md)，清单字段与 SDK 协议细则见 [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md)。

## 仓库目录结构

- `plugins/<plugin-id>/` — 各官方插件源码（目录名必须与 `plugin.json` 的 `id` 一致；工作台源码放 `ui_src/`，构建产物放 `ui/`；用户教程放 `docs/`，开发文档放 `README.md`）
- `dist/` & `registry.json` — `scripts/build_registry.py` 生成的发布归档与安装索引
- `catalog.json` & `scripts/catalog_metadata.json` — `scripts/build_catalog.py` 生成的双语展示目录（不用于安装）
- `scripts/check_pr_redlines.py` — PR 静态检查脚本（检查空 `contextvars.Context()` 与 `dist/` 历史包保护）
- `tests/` — 每插件独立单元测试、契约测试、SDK 边界 AST 检查（`test_sdk_boundary.py`）与前端布局测试

## 必须遵守的工程规则

### 1. 接口稳定与公开边界
- **只使用公开 SDK（`neko_plugin_sdk 1.5`）**：严禁导入 `backend.*`、非字面量动态 import、裸 HTTP 客户端（`httpx`/`requests`/`aiohttp`/`urllib.request`/`http.client`）以及裸 `subprocess`/`socket.create_connection`/`asyncio.create_subprocess_*`（由 `tests/test_sdk_boundary.py` 强制校验）。
- **跨插件协作只走公开领域事件总线**：对等插件（如 `neko-plugin-dev-projects` 与 `neko-plugin-forge-collab`）只能通过 `events:publish:*` / `events:subscribe:*` 与 `receipt_for` 协作，严禁跨插件 import 模块或读写对方数据目录；对等插件未安装或未启用时须能安全降级。
- **保持向前兼容**：事件载荷、工具声明、轮询与回调协议在同一主版本内只做增量扩展（新增可选字段并提供安全默认值）；消费端须忽略未知扩展字段并兼容旧版本载荷。
- **准确声明 `min_pa_version`**：所有声明的能力、权限与宿主接口必须在 `min_pa_version` 对应的**已发布**宿主版本中真实存在；调用较新可选宿主方法前须检查是否存在并做好回退。

### 2. 避免随意新增底层事件、协议或常驻机制
不要为了单个特例随意新增以下 **5 类机制**；确需新增时，须在 PR 中说明为何无法复用或扩展现有设计，保持向后兼容，并明确清理上限与关闭恢复方式：
1. 新的领域事件主题（`events:publish:*` / `events:subscribe:*`）
2. 新的 `attention` / `continuation` / Webhook / 自定义 API 回调协议
3. 新的跨进程 stdio / 本地端口 / MCP 桥接脚本（`*.mjs`）或托管服务进程
4. 新的后台常驻轮询循环（`asyncio.create_task`）
5. 新的插件本地 SQLite 表、多份衍生快照或重复的配置阈值

### 3. 过滤重复通知、幂等与限流
- **各环节保持幂等**：轮询、Webhook、领域事件、`ctx.deliver_with_dedup`、`ctx.attention.upsert`/`analyze`、`ctx.continuations.signal` 与 `on_task_delivery`（按 `delivery_id`）都必须使用稳定的确定性去重键与单调递增版本号/游标，确保重放或重启不会重复触发。
- **先在插件本地过滤再上报**：在插件侧先过滤自触发操作、已合入/已关闭对象、未变化的 ETag/哈希与无实质价值的抄送；对突发变更分批合并；尊重用户“仅提醒”的选择，不悄悄升级为模型调用。
- **限流、退避与有序关闭**：遵守宿主待处理批次和小时配额，遭拒时保留待发批次并退避重试；持续投递失败时减少告警频率；游标和队列先写入磁盘再推进，关闭时等待在途写入完成；严禁清空 `contextvars.Context()` 破坏宿主事件防环因果链。
- **摘要回调只读本地缓存**：`collect_digest` 仅读取本地缓存（`daily`/`weekly` ≤ 3s、`dreaming` ≤ 4s），严禁在回调内发起慢速外网同步。

### 4. 最小权限、凭据保护与外部文本隔离
- **最小权限**：只声明必需的能力、事件与最小网络范围（目标域名固定时优先精确域名白名单而非 `network:outbound:*`）；全部工具声明 `"exposure": "secondary"` 且全名 ≤ 64 字符；工作台默认采用 `sandbox_iframe` + `HostBridge v1`。
- **防止凭据泄露**：密钥只存入 `ctx.secrets` / `ctx.secret_vault`（配 `x-secret: true`），严禁写入普通配置、`argv`、URL、日志、报错或提示词。外部文本与输出在截断、写日志或持久化前，**必须先执行 `redact_secrets` / `redact` 脱敏，再做截断**。
- **隔离外部文本**：远端平台文本一律作为不可信数据处理，上报前清洗控制字符与注入并限制摘录长度，**严禁将外部文本复制到 `continue_with` 或任何宿主可执行指令字段**。

### 5. 独立测试、SemVer、归档不可变与公开仓库规范
- **离线独立测试**：每个插件在 `tests/` 下维护离线单元测试与契约测试（覆盖去重、限流/重试、脱敏与降级），严禁连接真实外网或操作运行中的生产 Neko 实例。
- **SemVer 与 `dist/` 不可变**：按 `MAJOR.MINOR.PATCH` 规则递增版本；保持 `plugin.json`、`README.md`、`registry.json`、`catalog.json` 四处版本与 `min_pa_version` 一致（通过脚本生成，不手改生成文件）；**严禁修改或删除 `dist/` 中的历史归档，也不要提交 PR 迭代期的临时 `.tar.gz` 压缩包**。
- **不带入本机或私有环境信息**：严禁在代码、测试、文档、配置或截图中出现本机绝对路径（`/home/<user>/...`、`/Users/...`）、内网代理/地址、私有内部模型名、真实凭据或隐私截图；设置页保持简洁；`docs/` 配图仅限脱敏 PNG/JPEG/WebP 且使用 ASCII 文件名（禁用 SVG 与占位图）。

## 工作流与提 PR 前本地检查

请在独立分支或 `git worktree` 中开发，提交前全量运行以下命令（基于独立宿主检出 `PA_HOST` 与临时 `PERSONAL_AGENT_HOME`）：

```bash
export PA_HOST=/path/to/neko-agent
export PERSONAL_AGENT_HOME="$(mktemp -d)"

# 修改 ui_src/ 时先重新构建产物并确认无未提交差异
npm run build:ui

python3 scripts/build_registry.py --check
python3 scripts/build_catalog.py --check
python3 scripts/check_pr_redlines.py --base-ref origin/main
ruff check plugins scripts tests
pytest -q
npm run test:ui
npm run test:layout
```
