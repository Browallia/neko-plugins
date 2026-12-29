# Neko 官方插件仓库（`neko-plugins`）开发与贡献指南

欢迎向 Neko 插件生态提交新插件、功能增强或缺陷修复。本文档说明本仓库的工程规范、接口协作原则、安全要求与发布流程；完整清单字段与 SDK 协议细则请参阅 **[`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md)**。

**提 PR 前，请先对照本指南与 `docs/DEVELOPMENT.md` 逐项检查，并如实勾选 [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md)。** 若使用 AI 编程助手协助开发，请先让它阅读 [`AGENTS.md`](AGENTS.md)。

---

## 1. 宿主与跨插件接口稳定

插件与宿主、插件与插件之间独立演进，应始终坚持松耦合与接口稳定：

- **只依赖公开接口，不触碰宿主内部实现**：所有宿主交互必须通过 `neko_plugin_sdk` 公开接口、`plugin.json` 标准清单字段与 `HostBridge v1` 完成。**严禁**导入任何 `backend.*` 私有模块、直接读写宿主内部 SQLite 表，或依赖未文档化的运行时内部状态（由 `tests/test_sdk_boundary.py` 强制校验）。
- **跨插件协作只走公开领域事件总线**：对等插件之间（如 `neko-plugin-dev-projects` 与 `neko-plugin-forge-collab`）只能通过宿主公开事件总线（`events:publish:*` / `events:subscribe:*` 与 `receipt_for` 回执）及约定好的载荷格式协作。**严禁**跨插件 import 对方源码、读取对方数据目录，或默认对等插件一定已安装并启用——对等插件未安装、停用或超时时必须能安全降级。
- **事件载荷、工具声明、轮询与回调协议保持向前兼容**：
  - 同一主版本内只做**增量扩展**（新增可选字段并提供安全默认值）；严禁重命名或删除已有事件字段、更改字段类型、在无迁移路径下收紧工具参数 Schema，或破坏既有回调返回结构。
  - 消费端必须忽略未知扩展字段，并对历史或缺省载荷做好兼容。
- **准确声明 `min_pa_version` 并做好能力检测**：`plugin.json` 中声明的所有能力、权限、事件模式与宿主回调，必须在 `min_pa_version` 对应的**已发布**宿主版本中真实存在；不要提前声明宿主尚未合入或未升级 `VERSION` 的能力。调用较新可选宿主接口（如 `ctx.attention.analyze`）前，应检查方法是否存在，在旧版本宿主上平滑回退为普通提醒。

---

## 2. 避免随意新增底层事件、协议或常驻机制

底层事件主题、跨进程桥接脚本、常驻轮询循环与本地数据表一旦发布，就会带来长期的兼容和维护负担。**不要为了单个特例新开一层抽象。**

新增以下 **5 类机制**前，须先评估是否能复用现有能力：

1. **领域事件主题**（`events:publish:*` / `events:subscribe:*`，尤其是跨插件协作主题）：优先复用既有事件并通过可选字段扩展，避免把相似操作拆成过多细碎事件。
2. **自定义回调与上报协议**（新的 `attention` / `continuation` / Webhook 载荷结构或自定义 API 协议）：优先复用标准 `ctx.attention`、`ctx.continuations`、`DigestProvider` 与 `HostBridge v1`。
3. **跨进程桥接或托管子进程**（新增 `*.mjs` stdio 桥、本地端口服务或 `ctx.services` 进程）：先确认无法通过现有公开 SDK 接口或宿主托管能力解决。
4. **后台常驻轮询循环**（新增 `asyncio.create_task` 定时循环）：优先合并进插件现有的单一轮询或同步周期，避免同插件内多条定时器争抢状态与配额。
5. **插件本地 SQLite 表、衍生缓存与配置阈值**：优先复用既有规范化表结构与统一配置项，不重复存多份同类快照。

**确需新增时，须在 PR 中明确以下三点**：① 说明为何无法复用或扩展现有机制；② 保持新增接口增量向后兼容；③ 同步写清数据保留与清理上限、限流退避及关闭恢复方式。

---

## 3. 过滤重复通知、幂等、限流与有序关闭

外部平台事件频率高且容易抖动，插件应先把无效或重复通知拦在进入宿主和用户界面之前：

- **各环节保持幂等去重**：外部轮询、Webhook 接入、领域事件发布、消息推送（`ctx.deliver_with_dedup`）、提醒/分析写入（`ctx.attention.upsert` / `analyze`）、接续信号（`ctx.continuations.signal`）及任务回执（`on_task_delivery` 按 `delivery_id`）都必须使用稳定的确定性去重键与单调递增版本号/游标，确保重放、重试与重启不会产生重复卡片、重复分诊或重复计费。
- **先在插件本地过滤，再上报宿主**：在插件侧先过滤自触发操作、已合入/已关闭对象、未变化的 ETag/内容哈希、无实质变化的例行抄送与升级前的历史积压。用户明确选择「仅提醒」的事项严禁升级为模型分析；摘要回调（`collect_digest`）必须只读本地缓存快速返回（≤ 3–4 秒），绝不在回调中发起慢速外网同步。
- **分批合并、限流与退避**：对同一对象或仓库的突发变更按批合并，不逐条频繁推送或塞满宿主队列；遵守宿主待处理批次与每小时配额限制，返回 `False` 时保留待发批次并按退避策略稍后重试；持续投递失败时控制告警频率（同一目标达到上限后仅提示一次，直至恢复成功）。
- **先写入磁盘再推进状态，关闭时可恢复**：游标、去重记录与待发批次须先原子写入磁盘再推进；插件停用或宿主关闭时等待在途写入完成，未执行请求留待下次启动恢复，且严禁清空 `contextvars.Context()` 破坏宿主事件防环因果链。

---

## 4. 最小权限、凭据保护与外部文本隔离

- **最小权限与清晰边界**：`plugin.json` 只声明真实需要的能力、事件主题与最小网络范围（目标主机固定时优先使用精确域名白名单而非 `network:outbound:*`，无明确需求不申请 `network:private` / `network:loopback`）。所有工具必须声明 `"exposure": "secondary"` 且全名 `plugin__<plugin-id>__<tool-name>` ≤ 64 字符；所有出站请求必须通过 `ctx.http`，禁止裸用 HTTP 客户端和非托管子进程。
- **凭据不进入日志、提示词、URL 或普通配置**：令牌与密钥只存入 `ctx.secrets` / `ctx.secret_vault`（配置项标记 `x-secret: true`），严禁写入普通配置、命令行 `argv`、URL 内嵌凭据、日志、异常消息或发往模型的提示词和摘要。
- **先脱敏，再截断**：外部载荷、错误文本与工具输出在截断、写日志、写入磁盘或提交宿主前，必须**先调用 `redact_secrets` / `redact` 脱敏**，再按长度截断，防止截断把密钥切半导致脱敏失效。
- **隔离外部不可信文本**：远端议题/PR 标题、评论、Commit 信息、Webhook 正文等一切外部文本都一律视为**不可信数据**，绝不能当作指令执行。上报宿主前须清洗控制字符与格式注入、限制摘录长度，并**严禁将外部文本复制到 `continue_with` 或任何宿主可执行指令字段**。
- **合理标注数据敏感度**：准确声明 `DigestProvider` 敏感度（`normal` / `personal` / `sensitive`，其中 `sensitive` 强制默认关闭），在个人摘要中剥离本机路径、邮箱与私密链接；不得越权读取外部本地数据库或未授权目录。

---

## 5. 独立测试、SemVer 版本规则与公开仓库规范

- **每个插件维护独立离线单测**：每个插件在 `tests/` 下维护独立单元测试与契约测试，覆盖核心逻辑、幂等去重、限流与失败重试、脱敏与外部文本边界，以及对等插件缺失时的降级路径。测试必须完全离线可复现，严禁依赖真实外网、真实密钥或运行中的 Neko 实例（集成测试统一使用独立临时 `PERSONAL_AGENT_HOME` 与指定的 `PA_HOST`）。
- **严格遵守 SemVer（`MAJOR.MINOR.PATCH`）**：
  - `PATCH`：向后兼容的缺陷修复、过滤与容错改进、文案或文档修正；
  - `MINOR`：向后兼容的新工具、可选事件字段、新视图或新能力；
  - `MAJOR`（以及 `0.x` 阶段明确标注的破坏性变更）：配置、事件载荷或工具契约的不兼容变动，须写明迁移说明并核对升级后的 `permission_diff` 变化。
- **四处版本保持一致，`dist/` 历史包不可改动**：发布变更时递增 `plugins/<id>/plugin.json` 的 `version`，通过脚本重新生成 `registry.json` 与 `catalog.json` 并同步更新根 `README.md` 表格。**严禁修改或删除 `dist/` 中已发布的历史 `.tar.gz` 归档，也不要提交 PR 迭代期的未发布临时归档。**
- **不要带入本机路径或私有环境信息**：严禁在源码、测试、样例、文档、`catalog_metadata.json` 或截图中出现本机绝对路径（`/home/<user>/...`、`/Users/...`）、内网地址/代理、私有内部模型名、真实 Token 或个人隐私数据。用户图文教程放 `plugins/<id>/docs/`，开发文档放 `plugins/<id>/README.md`；配图仅限脱敏 PNG/JPEG/WebP、使用 ASCII 文件名且满足体积上限（单图 ≤ 1 MiB、总计 ≤ 6 MiB），禁用 SVG 与占位图。

---

## 6. 开发工作流与提 PR 前本地检查

请在独立分支或 `git worktree` 中开发，每个 PR 聚焦单一明确目标，提交前在本地完整运行以下命令：

```bash
export PA_HOST=/path/to/neko-agent
export PERSONAL_AGENT_HOME="$(mktemp -d)"

# 1. 若修改了前端工作台（ui_src/），先重新构建并确认无未提交差异
npm ci
npm ci --prefix "$PA_HOST/frontend"
npm run build:ui

# 2. 归档一致性、展示目录与 PR 静态检查
python3 scripts/build_registry.py --check
python3 scripts/build_catalog.py --check
python3 scripts/check_pr_redlines.py --base-ref origin/main

# 3. 代码检查与 Python 全量测试（含 tests/test_sdk_boundary.py）
ruff check plugins scripts tests
pytest -q

# 4. 前端工作台测试与浏览器布局回归（涉及 UI 时必跑）
npm run test:ui
"$PA_HOST/frontend/node_modules/.bin/playwright" install chromium
npm run test:layout
```
