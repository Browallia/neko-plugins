## 变更说明 / Summary

- **涉及插件 / Plugin(s)**：`neko-plugin-<id>`（若仅文档或脚本改动可写 `docs` / `repo`）
- **版本变更 / Version**：`<old> -> <new>`（SemVer：`PATCH` / `MINOR` / `MAJOR`；`min_pa_version`: `<x.y.z>`）
- **变更摘要 / What changed**：
  - <填写本次主要变更 / Describe key changes>
- **是否新增底层事件、协议或常驻机制 / New core mechanisms**：无 / None *(若新增领域事件主题、自定义回调协议、跨进程桥接脚本、常驻轮询循环或本地 SQLite 表，请说明无法复用现有机制的原因、兼容边界与清理/关闭方式。)*
- **关联宿主 PR / Issue（如有）**：

---

## 本地验证结果 / Verification

> 请在提交 PR 前本地完整运行并如实勾选；命令见 [`CONTRIBUTING.md`](../CONTRIBUTING.md) 与 [`docs/DEVELOPMENT.md`](../docs/DEVELOPMENT.md#本地测试与发布流程)。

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

## 提 PR 前自查清单 / Self-Review Checklist

请先通读 **[贡献指南 (`CONTRIBUTING.md`)](../CONTRIBUTING.md)**、**[Agent 指南 (`AGENTS.md`)](../AGENTS.md)** 与 **[开发规范与自查要点 (`docs/DEVELOPMENT.md`)](../docs/DEVELOPMENT.md#提-pr-前自查要点)**，并逐项核对：

### 1. 宿主版本、接口兼容与清单规范 / Host Version, Compatibility & Manifest
- [ ] `min_pa_version` 与**已发布**宿主版本的真实能力一致，未提前声明未发布的权限、事件或宿主新接口；调用可选新宿主方法前已做存在性检测与回退。
- [ ] 事件载荷、工具声明、轮询与回调协议保持增量向前兼容；跨插件仅通过宿主公开领域事件总线协作，对等插件缺失时可安全降级。
- [ ] 遵守最小权限原则（目标域名固定时优先精确白名单）；所有工具均声明 `"exposure": "secondary"`，且全名 `plugin__<plugin-id>__<tool-name>` ≤ 64 字符。

### 2. 谨慎新增底层机制、过滤与幂等 / Core Mechanisms, Filtering & Idempotency
- [ ] 未随意新增领域事件主题、自定义回调协议、跨进程桥接脚本、常驻轮询循环或冗余 SQLite 表（确需新增已说明无法复用的原因，并明确留存清理与兼容边界）。
- [ ] 外部轮询、Webhook、事件上报与任务回执均使用稳定去重键与单调版本/游标；先在本地过滤无效或重复通知并分批合并；遭宿主限流时保留退避重试，关闭时等待在途写入完成。

### 3. 事件总线、进程安全与凭据保护 / Event Bus, Process Safety & Privacy
- [ ] 未在插件内清空或重置 `contextvars.Context()` 绕过宿主事件防环因果链；严格遵守 `neko_plugin_sdk` 边界（无 `backend.*`、无裸 HTTP、无非托管子进程或越权读写）。
- [ ] 凭据仅存 `ctx.secrets`/`ctx.secret_vault`，不进入普通配置、日志、URL 或提示词；外部输出与载荷**先脱敏再截断**；外部文本严格作为不可信数据清洗限长，未复制到 `continue_with` 等指令字段。

### 4. 独立测试、SemVer 与 `dist/` 历史包保护 / Testing, SemVer & `dist/` Immutability
- [ ] 新增或修改逻辑具备独立离线单测与契约测试（覆盖幂等、限流/重试、脱敏与降级），不依赖外网、真实密钥或运行中的 Neko 实例。
- [ ] 版本号符合 SemVer 规则，根 `README.md`、`plugins/<id>/plugin.json`、`registry.json` 与 `catalog.json` 中的插件版本及最低宿主版本一致。
- [ ] 未修改或删除 `dist/` 中已发布的历史归档，且未混入本 PR 迭代期未发布的临时 `.tar.gz` 压缩包。

### 5. 配置页、文档与公开仓库规范 / Settings UI, Docs & Public Repo Standards
- [ ] 配置页保持简洁（默认仅展开主流程必填项，低频项折叠进 `advanced`，未堆砌长教程或源码）。
- [ ] 用户图文教程（`docs/`）与开发者文档（`README.md`）职责分离；无本机绝对路径、内网代理、私有模型名或隐私截图；无占位图或 SVG，配图满足 ASCII 命名与体积限制（单图 ≤ 1 MiB、总计 ≤ 6 MiB）。
