# Neko 官方插件仓库（`neko-plugins`）开发与贡献指南

欢迎向 Neko 插件生态提交新插件、功能增强或缺陷修复。本文档约定本仓库的工程纪律、协作契约、安全红线与发布流程；完整清单字段与 SDK 协议细则请参阅 **[`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md)**。

**提 PR 前，请先对照本指南与 `docs/DEVELOPMENT.md` 逐项自查，并如实勾选 [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md)。** 若使用 AI Coding Agent 开发，请先让其阅读 [`AGENTS.md`](AGENTS.md)。

---

## 1. 插件与宿主、跨插件契约稳定

插件与宿主、插件与插件之间是长期独立演进的松耦合关系，稳定契约优先于临时捷径：

- **仅依赖公开契约，不触碰宿主私有实现**：所有宿主交互必须通过 `neko_plugin_sdk` 公开端口、`plugin.json` 标准清单字段与 `HostBridge v1` 完成。**严禁**导入任何 `backend.*` 私有模块、直接读写宿主内部 SQLite 表或依赖未文档化的运行时内部状态（由 `tests/test_sdk_boundary.py` 强制校验）。
- **跨插件协作只走公开领域事件总线**：对等插件之间（如 `neko-plugin-dev-projects` 与 `neko-plugin-forge-collab`）必须且只能通过宿主公开事件总线（`events:publish:*` / `events:subscribe:*` 与 `receipt_for` 回执机制）及明确约定的载荷格式协作。**严禁**跨插件 import 对方源码、读取对方数据目录，或强假设对等插件已安装/已启用——对等插件缺席、停用或超时时必须优雅降级。
- **事件载荷、工具声明、轮询与回调协议坚持向前兼容**：
  - 同一主版本内只做**增量演进**（新增可选字段并提供安全默认值）；严禁重命名或删除已有事件字段、改变字段类型、无迁移路径地收紧工具参数 Schema，或破坏既有回调返回结构。
  - 消费端必须忽略未知扩展字段，并对历史/缺省载荷安全兼容。
- **严格对齐 `min_pa_version` 并做能力探测**：`plugin.json` 声明的所有能力、权限、事件模式与宿主回调，必须在 `min_pa_version` 对应的**已发布**宿主版本中真实存在；严禁抢先声明宿主尚未合入或未升 `VERSION` 的能力。调用较新可选宿主接口（如 `ctx.attention.analyze`）前应检测方法存在性，在低版本宿主上平滑回退为普通提醒。

---

## 2. 底层事件、协议与机制「非必要不新增」

底层事件主题、跨进程桥接脚本、常驻轮询循环与持久化表一旦发布，就会成为长期需要维护和兼容的契约负担。**严禁为单个特例新开一层抽象。**

以下 **5 类受控底层设施** 新增前必须经过评估：

1. **领域事件主题**（`events:publish:*` / `events:subscribe:*`，尤其是跨插件协作主题）：优先复用既有事件并通过可选字段扩展，避免把相似操作拆成过多细碎动词。
2. **自定义回调/上报协议**（新的 `attention` / `continuation` / Webhook 载荷结构或自定义 API 协议）：优先复用标准 `ctx.attention`、`ctx.continuations`、`DigestProvider` 与 `HostBridge v1`。
3. **跨进程桥接或托管子进程**（新增 `*.mjs` stdio 桥、本地端口服务或 `ctx.services` 进程）：确认无法通过现有公开 SDK 端口或宿主托管能力解决。
4. **后台常驻轮询循环**（新增 `asyncio.create_task` 定时循环）：优先合并进插件既有单一轮询/同步周期，避免同插件内多条定时器争抢状态与配额。
5. **插件本地 SQLite 表、衍生缓存与配置阈值**：优先复用既有规范化表结构与统一配置项，不重复存多份同类快照。

**三步门禁**：① 在 PR 中说明为何无法复用或扩展既有设施；② 保持新增契约增量向后兼容；③ 同步写清留存/清理上界、限流退避与关停恢复策略。

---

## 3. 降噪、幂等、限流与优雅关停

外部平台数据高频且容易抖动，插件必须把噪音挡在进入宿主与用户界面之前：

- **全链路幂等去重（Idempotency）**：外部轮询、Webhook 接入、领域事件发布、消息推送（`ctx.deliver_with_dedup`）、提醒/分析写入（`ctx.attention.upsert` / `analyze`）、接续信号（`ctx.continuations.signal`）及任务回执（`on_task_delivery` 按 `delivery_id`）必须具备稳定的确定性去重键与单调递增版本号/游标，保证重放、重试与重启绝不产生重复卡片、重复分诊或重复计费。
- **本地先降噪，再上报宿主**：在插件侧先过滤自触发事件、已合入/已关闭对象、未变化的 ETag/内容哈希、无实质价值的例行抄送与升级前历史积压。用户明确选择「仅提醒」的事项严禁升级为模型分析；摘要回调（`collect_digest`）必须本地快读（≤ 3–4 秒），绝不在回调中发起慢速外网同步。
- **聚合分批、限流与退避**：对同一对象/仓库的突发变更做批次聚合，不逐条刷屏或打穿宿主队列；遵守宿主待处理批次与每小时配额限制，返回 `False` 时保留批次并按退避策略稍后重试；持续投递失败时对同一会话/通道收敛告警频次（达到上限仅提示一次，直至恢复成功）。
- **先落盘再确认，关停可恢复**：游标、去重记录与待发批次须先原子持久化再推进；插件停用或宿主关停时等待在途写入完成，未执行请求留待下次启动恢复，且严禁清空 `contextvars.Context()` 破坏宿主事件防环因果链。

---

## 4. 安全最小权限与隐私脱敏

- **最小权限与显式边界**：`plugin.json` 只申报真实需要的能力、事件主题与最小网络范围（目标主机固定时优先精确域名白名单而非 `network:outbound:*`，无明确需求不申请 `network:private` / `network:loopback`）。所有工具必须声明 `"exposure": "secondary"` 且全名 `plugin__<plugin-id>__<tool-name>` ≤ 64 字符；所有出站网络必须走 `ctx.http`，禁止裸 HTTP 客户端与非托管子进程。
- **凭据绝不进入日志、提示词、URL 或普通配置**：令牌与密钥只存入 `ctx.secrets` / `ctx.secret_vault`（配置项标记 `x-secret: true`），严禁写入普通配置、命令行 `argv`、URL 内嵌凭据、日志、异常消息或发往模型的提示词/摘要。
- **先脱敏再截断**：外部载荷、错误文本与工具输出在截断、打日志、落盘或交给宿主前，必须**先调用 `redact_secrets` / `redact` 完成脱敏**，再做长度裁剪，防止截断把密钥切半绕过脱敏规则。
- **外部文本标记与隔离边界**：远端议题/PR 标题、评论、Commit 信息、Webhook 正文等一切外部文本一律视为**不可信资料**，绝不可当作指令执行。上报宿主前须清洗控制字符与格式注入、限制摘录字数，并**严禁把外部文本复制进 `continue_with` 或任何宿主可执行指令字段**。
- **数据分级与用户知情**：准确标注 `DigestProvider` 敏感度（`normal` / `personal` / `sensitive`，其中 `sensitive` 强制默认关闭），在个人摘要中剥离本机路径、邮箱与私密链接；不得越权读取外部本地数据库或未授权目录。

---

## 5. 独立测试、SemVer 版本语义与开源卫生

- **每插件独立可离线单测**：每个插件在 `tests/` 下维护独立单元测试与契约测试，覆盖核心逻辑、幂等去重、限流与失败重试、脱敏与外部文本边界、以及对等插件缺失时的降级路径。测试必须完全离线可复现，严禁依赖真实外网、真实密钥或运行中的 Neko 实例（集成测试统一使用独立临时 `PERSONAL_AGENT_HOME` 与指定 `PA_HOST`）。
- **清晰遵守 SemVer（`MAJOR.MINOR.PATCH`）**：
  - `PATCH`：向后兼容的缺陷修复、降噪与容错改进、文案/文档修正；
  - `MINOR`：向后兼容的新工具、可选事件字段、新视图或新能力；
  - `MAJOR`（以及 `0.x` 阶段明确标注的破坏性变更）：配置、事件载荷或工具契约的不兼容变动，须写清迁移说明并明确升级后的 `permission_diff` 变化。
- **四处版本一致与 `dist/` 不可变纪律**：发布变更时递增 `plugins/<id>/plugin.json` 的 `version`，用脚本重新生成 `registry.json` 与 `catalog.json` 并同步更新根 `README.md` 表格。**严禁修改或删除 `dist/` 中已发布的历史 `.tar.gz` 归档，也严禁提交 PR 迭代期的未发布中间废包。**
- **零本机路径与内部依赖耦合**：严禁在源码、测试、样例、文档、`catalog_metadata.json` 或截图中提交本机绝对路径（`/home/<user>/...`、`/Users/...`）、内网地址/代理、私有内部模型名、真实 Token 或个人隐私数据。用户图文教程放 `plugins/<id>/docs/`，开发文档放 `plugins/<id>/README.md`；配图仅限脱敏 PNG/JPEG/WebP、ASCII 文件名且满足体积上限（单图 ≤ 1 MiB、总计 ≤ 6 MiB），禁 SVG 与占位图。

---

## 6. 开发工作流与提 PR 前全量门禁

请在独立分支或 `git worktree` 中开发，每次 PR 聚焦单一明确目标，提交前本地全量跑通以下命令：

```bash
export PA_HOST=/path/to/neko-agent
export PERSONAL_AGENT_HOME="$(mktemp -d)"

# 1. 若修改了前端工作台（ui_src/），先重新构建并验证无未提交漂移
npm ci
npm ci --prefix "$PA_HOST/frontend"
npm run build:ui

# 2. 打包一致性、展示目录与 PR 红线校验
python3 scripts/build_registry.py --check
python3 scripts/build_catalog.py --check
python3 scripts/check_pr_redlines.py --base-ref origin/main

# 3. 静态检查与 Python 全量测试（含 tests/test_sdk_boundary.py）
ruff check plugins scripts tests
pytest -q

# 4. 前端工作台测试与浏览器布局回归（涉及 UI 时必跑）
npm run test:ui
"$PA_HOST/frontend/node_modules/.bin/playwright" install chromium
npm run test:layout
```
