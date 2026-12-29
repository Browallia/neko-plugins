# AGENTS.md — Neko 官方插件仓库（`neko-plugins`）开发指令

本仓库维护 **[Neko](https://github.com/Browallia/neko-agent)** 的官方开源插件、归档索引（`registry.json`）与双语展示目录（`catalog.json`）。开始规划或改写代码前请先通读本文件；完整贡献流程见 [`CONTRIBUTING.md`](CONTRIBUTING.md)，完整清单与 SDK 协议细则见 [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md)。

## 仓库结构速览

- `plugins/<plugin-id>/` — 各官方插件源码（目录名必须与 `plugin.json` 的 `id` 一致；工作台源码放 `ui_src/`，构建产物放 `ui/`；用户教程放 `docs/`，开发文档放 `README.md`）
- `dist/` & `registry.json` — `scripts/build_registry.py` 生成的发布归档与安装索引
- `catalog.json` & `scripts/catalog_metadata.json` — `scripts/build_catalog.py` 生成的双语展示目录（不用于安装）
- `scripts/check_pr_redlines.py` — PR 红线静态校验（禁止空 `contextvars.Context()` 与 `dist/` 历史篡改/废包）
- `tests/` — 每插件独立单元测试、契约测试、SDK 边界 AST 校验（`test_sdk_boundary.py`）与前端布局测试

## 不可突破的工程红线

### 1. 契约稳定与公开边界
- **只用公开 SDK（`neko_plugin_sdk 1.5`）**：严禁导入 `backend.*`、非字面量动态 import、裸 HTTP 客户端（`httpx`/`requests`/`aiohttp`/`urllib.request`/`http.client`）及裸 `subprocess`/`socket.create_connection`/`asyncio.create_subprocess_*`（由 `tests/test_sdk_boundary.py` 强制校验）。
- **跨插件协作只走公开领域事件总线**：对等插件（如 `neko-plugin-dev-projects` 与 `neko-plugin-forge-collab`）必须通过 `events:publish:*` / `events:subscribe:*` 与 `receipt_for` 协作，严禁跨插件 import 模块或读写对方数据目录；对等插件未安装或未启用时必须优雅降级。
- **向前兼容**：事件载荷、工具声明、轮询与回调协议在同一主版本内只做增量演进（新增可选字段+安全默认值）；消费端必须忽略未知扩展字段并兼容老版本载荷。
- **`min_pa_version` 对齐**：所有声明的能力、权限与宿主接口必须在 `min_pa_version` 对应的**已发布**宿主版本中真实存在；调用较新可选宿主方法前须做能力探测与降级。

### 2. 底层事件、协议与机制「非必要不新增」
以下 **5 类受控设施** 严禁为单个特例随意新增；确需新增必须在 PR 中证明无法复用或扩展既有设施，保持向后兼容，并同步定义清理上界与关停恢复策略：
1. 新的领域事件主题（`events:publish:*` / `events:subscribe:*`）
2. 新的 `attention` / `continuation` / Webhook / 自定义 API 回调协议
3. 新的跨进程 stdio / 本地端口 / MCP 桥接脚本（`*.mjs`）或托管服务进程
4. 新的后台常驻轮询循环（`asyncio.create_task`）
5. 新的插件本地 SQLite 表、多份衍生快照或重复配置阈值

### 3. 降噪、幂等与限流
- **全链路幂等**：轮询、Webhook、领域事件、`ctx.deliver_with_dedup`、`ctx.attention.upsert`/`analyze`、`ctx.continuations.signal` 与 `on_task_delivery`（按 `delivery_id`）均须使用稳定的确定性去重键与单调版本号/游标，重放或重启绝不重复触发。
- **本地先降噪再上报**：在插件侧先过滤自触发、已合入/已关闭对象、未变化 ETag/哈希与无实质价值的抄送；对突发变更分批聚合；尊重用户“仅提醒”选择，绝不悄悄升级为模型调用。
- **限流、退避与优雅关停**：遵守宿主待处理批次和小时配额，遭拒时保留待发批次并退避重试；持续投递失败收敛告警频次；游标和队列先落盘再推进，关停时等在途写入完成；严禁清空 `contextvars.Context()` 破坏事件防环因果链。
- **摘要快读**：`collect_digest` 仅读本地缓存（`daily`/`weekly` ≤ 3s、`dreaming` ≤ 4s），严禁在回调内发起慢速外网同步。

### 4. 安全最小权限与隐私脱敏
- **最小权限**：只声明必需能力、事件与最小网络域名（固定域名优先精确白名单而非 `network:outbound:*`）；全部工具声明 `"exposure": "secondary"` 且全名 ≤ 64 字符；工作台默认 `sandbox_iframe` + `HostBridge v1`。
- **凭据零泄漏**：密钥只进 `ctx.secrets` / `ctx.secret_vault`（配 `x-secret: true`），严禁写入普通配置、`argv`、URL、日志、报错或提示词。外部文本与输出在截断、打日志或持久化前，**必须先执行 `redact_secrets` / `redact` 脱敏再截断**。
- **外部文本隔离**：所有远端平台文本一律按不可信资料处理，上报前清洗控制字符与注入并限制摘录长度，**严禁将外部文本复制到 `continue_with` 或任何宿主可执行指令字段**。

### 5. 独立测试、SemVer、归档纪律与开源卫生
- **离线独立测试**：每个插件在 `tests/` 中维护离线单元测试与契约测试（覆盖去重、限流/重试、脱敏与降级），严禁连接真实外网或操作运行中的生产 Neko 实例。
- **SemVer 与 `dist/` 不可变**：按 `MAJOR.MINOR.PATCH` 语义递增版本；保持 `plugin.json`、`README.md`、`registry.json`、`catalog.json` 四处版本与 `min_pa_version` 一致（通过脚本生成，不手改生成文件）；**严禁修改/删除 `dist/` 历史归档或提交 PR 迭代期的中间 `.tar.gz` 废包**。
- **开源卫生**：零本机绝对路径（`/home/<user>/...`、`/Users/...`）、零内网代理/地址、零内部私有模型名、零真实凭据或隐私截图；设置页保持极简；`docs/` 配图仅限脱敏 PNG/JPEG/WebP 且 ASCII 命名（禁 SVG 与占位图）。

## 工作流与提 PR 前必跑门禁

在独立分支或 `git worktree` 中开发，提交前全量跑通（基于独立宿主检出 `PA_HOST` 与临时 `PERSONAL_AGENT_HOME`）：

```bash
export PA_HOST=/path/to/neko-agent
export PERSONAL_AGENT_HOME="$(mktemp -d)"

# 修改 ui_src/ 时先重编产物并确保无未提交差异
npm run build:ui

python3 scripts/build_registry.py --check
python3 scripts/build_catalog.py --check
python3 scripts/check_pr_redlines.py --base-ref origin/main
ruff check plugins scripts tests
pytest -q
npm run test:ui
npm run test:layout
```
