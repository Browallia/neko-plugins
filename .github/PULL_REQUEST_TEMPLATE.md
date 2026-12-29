## 变更说明 / Summary

- **涉及插件 / Plugin(s)**：`neko-plugin-<id>`（若仅文档/脚本改动可写 `docs` / `repo`）
- **版本变更 / Version**：`<old> -> <new>`（SemVer：`PATCH` / `MINOR` / `MAJOR`；`min_pa_version`: `<x.y.z>`）
- **变更摘要 / What changed**：
  - <填写本次主要变更 / Describe key changes>
- **是否新增受控底层设施 / New controlled primitives**：无 / None *(若新增领域事件主题、自定义回调协议、跨进程桥接脚本、常驻轮询循环或本地 SQLite 表，请说明无法复用既有设施的理由、兼容边界与清理/关停策略。)*
- **关联宿主 PR / Issue（如有）**：

---

## 验证结果 / Verification

> 请在提交 PR 前本地完整执行并如实勾选；命令参考 [`CONTRIBUTING.md`](../CONTRIBUTING.md) 与 [`docs/DEVELOPMENT.md`](../docs/DEVELOPMENT.md#本地测试与发布闭环)。

- [ ] `python3 scripts/build_registry.py --check` 通过
- [ ] `python3 scripts/build_catalog.py --check` 通过
- [ ] `python3 scripts/check_pr_redlines.py --base-ref origin/main` 通过
- [ ] `ruff check plugins scripts tests` 通过
- [ ] `PA_HOST=/path/to/neko-agent pytest -q` 通过（含每插件独立单测与 `tests/test_sdk_boundary.py`）
- [ ] `npm run build:ui && npm run test:ui && npm run test:layout` 通过（如涉及前端工作台改动 / N/A if no UI changes）

```text
# 可选：粘贴关键校验输出或测试统计 / Optional: paste verification output
```

---

## 提 PR 前自我评审清单 / Self-Review Checklist

请先通读 **[贡献指南 (`CONTRIBUTING.md`)](../CONTRIBUTING.md)**、**[Agent 指令 (`AGENTS.md`)](../AGENTS.md)** 与 **[开发规范与 PR 红线 (`docs/DEVELOPMENT.md`)](../docs/DEVELOPMENT.md#pr-红线与提-pr-前自我评审清单)**，并逐项完成自我评审：

### 1. 宿主版本、契约稳定与清单红线 / Host Version, Contract Stability & Manifest
- [ ] `min_pa_version` 与**已发布**宿主版本真实能力一致，未超前声明未发布权限、事件或宿主新接口；调用可选新宿主方法前已做能力探测与回退。
- [ ] 事件载荷、工具声明、轮询与回调协议保持增量向前兼容；跨插件仅通过宿主公开领域事件总线协作，对等插件缺失时可优雅降级。
- [ ] 遵守最小权限原则（固定域名优先精确白名单）；所有工具均声明 `"exposure": "secondary"`，且全名 `plugin__<plugin-id>__<tool-name>` ≤ 64 字符。

### 2. 底层设施门禁与降噪幂等 / Controlled Primitives, Noise Reduction & Idempotency
- [ ] 未随意新增领域事件主题、自定义回调协议、跨进程桥接脚本、常驻轮询循环或冗余 SQLite 表（确需新增已证明不可复用，并声明留存/清理与兼容边界）。
- [ ] 外部轮询、Webhook、事件上报与任务回执具备稳定去重键与单调版本/游标；本地先过滤无效噪声并分批聚合；遭宿主限流时保留退避重试，关停时等待在途写入完成。

### 3. 事件总线、进程安全与隐私脱敏 / Event Bus, Process Safety & Privacy
- [ ] 未在插件内清空或重置 `contextvars.Context()` 绕过宿主事件防环因果链；严格遵守 `neko_plugin_sdk` 边界（无 `backend.*`、无裸 HTTP、无非托管子进程或越权读写）。
- [ ] 凭据仅存 `ctx.secrets`/`ctx.secret_vault`，不入普通配置、日志、URL 或提示词；外部输出与载荷**先脱敏再截断**；外部文本严格作为不可信资料清洗限长，未复制进 `continue_with` 等指令字段。

### 4. 独立测试、SemVer 与 `dist/` 不可变纪律 / Testing, SemVer & `dist/` Immutability
- [ ] 新增/修改逻辑具备独立离线单测与契约测试（覆盖幂等、限流/重试、脱敏与降级），不依赖外网、真实密钥或运行中的 Neko 实例。
- [ ] 版本号符合 SemVer 语义，根 `README.md`、`plugins/<id>/plugin.json`、`registry.json` 与 `catalog.json` 的插件版本及最低宿主版本一致。
- [ ] 未修改或删除 `dist/` 中已有历史归档，且未混入本 PR 迭代期未发布的中间 `.tar.gz` 废包。

### 5. 配置页、文档与开源卫生 / Settings UI, Docs & Open-Source Hygiene
- [ ] 配置页保持极简（仅展开主路径必填项，低频项折叠进 `advanced`，未塞入长教程或源码）。
- [ ] 用户图文教程（`docs/`）与开发者文档（`README.md`）职责分离；零本机绝对路径、内网代理、内部模型名或隐私截图；无占位图或 SVG，配图满足 ASCII 命名与体积限制（单图 ≤ 1 MiB、总计 ≤ 6 MiB）。
