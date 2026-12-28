## 变更说明 / Summary

- **涉及插件 / Plugin(s)**：`neko-plugin-<id>`（若仅文档/脚本改动可写 `docs` / `repo`）
- **版本变更 / Version**：`<old> -> <new>`（`min_pa_version`: `<x.y.z>`）
- **变更摘要 / What changed**：
  - <填写本次主要变更 / Describe key changes>
- **关联宿主 PR / Issue（如有）**：

---

## 验证结果 / Verification

> 请在提交 PR 前本地完整执行并如实勾选；命令参考 [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md#本地测试与发布闭环)。

- [ ] `python3 scripts/build_registry.py --check` 通过
- [ ] `python3 scripts/build_catalog.py --check` 通过
- [ ] `python3 scripts/check_pr_redlines.py --base-ref origin/main` 通过
- [ ] `ruff check plugins scripts tests` 通过
- [ ] `PA_HOST=/path/to/neko-agent pytest -q` 通过（含 `tests/test_sdk_boundary.py`）
- [ ] `npm run build:ui && npm run test:ui && npm run test:layout` 通过（如涉及前端工作台改动 / N/A if no UI changes）

```text
# 可选：粘贴关键校验输出或测试统计 / Optional: paste verification output
```

---

## 提 PR 前自我评审清单 / Self-Review Checklist

请先通读 **[开发规范与 PR 红线 (`docs/DEVELOPMENT.md`)](docs/DEVELOPMENT.md#pr-红线与提-pr-前自我评审清单)**，并逐项完成自我评审：

### 1. 宿主版本与清单红线 / Host Version & Manifest
- [ ] `min_pa_version` 与**已发布**宿主版本真实能力一致，未超前声明未发布权限、事件或宿主新接口。
- [ ] 遵守最小权限原则；所有工具均声明 `"exposure": "secondary"`，且全名 `plugin__<plugin-id>__<tool-name>` ≤ 64 字符。

### 2. 事件总线与进程安全红线 / Event Bus & Process Safety
- [ ] 未在插件内清空或重置 `contextvars.Context()` 绕过宿主事件防环因果链。
- [ ] 严格遵守 `neko_plugin_sdk` 边界，未导入 `backend.*` 或裸 HTTP 客户端，未私拉阻塞/非托管子进程或读写敏感外部库。

### 3. 打包与 `dist/` 不可变纪律 / Packaging & `dist/` Immutability
- [ ] 根 `README.md`、`plugins/<id>/plugin.json`、`registry.json` 与 `catalog.json` 的插件版本及最低宿主版本一致。
- [ ] 未修改或删除 `dist/` 中已有历史归档，且未混入本 PR 迭代期未发布的中间 `.tar.gz` 废包。

### 4. 配置页与文档纪律 / Settings UI & Documentation
- [ ] 配置页保持极简（仅展开主路径必填项，低频项折叠进 `advanced`，未塞入长教程或源码）。
- [ ] 用户图文教程（`docs/`）与开发者文档（`README.md`）职责分离；无占位图或 SVG，配图已脱敏且满足 ASCII 命名与体积限制（单图 ≤ 1 MiB、总计 ≤ 6 MiB）。
