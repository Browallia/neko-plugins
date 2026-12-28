# Neko Plugins

[![Registry Schema](https://img.shields.io/badge/registry-1.0-blue)](registry.json)
[![Neko Host](https://img.shields.io/badge/Neko-1.4.0-brightgreen)](https://github.com/Browallia/neko-agent)
[![SDK API](https://img.shields.io/badge/neko__plugin__sdk-1.4-teal)](docs/DEVELOPMENT.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-informational)](LICENSE)

这里是 **[Neko](https://github.com/Browallia/neko-agent)** 的官方开源插件仓库，收录经过安全审核的官方插件源码、安装包与插件开发规范。

### 3 步安装插件

1. 打开 Neko，进入 **「插件 → 安装外部插件」**；
2. 粘贴官方插件源地址（推荐）：
   ```text
   https://raw.githubusercontent.com/Browallia/neko-plugins/main/registry.json
   ```
   也可以直接填本仓库 GitHub 地址，或单个插件的本地文件夹路径（`plugins/<plugin-id>`）。
3. 选中需要的插件，在详情页确认权限清单与校验指纹后，点击安装并启用即可。

---

## 官方插件一览

以下 10 个官方插件均采用 MIT 开源协议。你可以在 Neko 插件中心安装和升级。

| 插件 | 版本 | 最低 Neko 版本 | 主要用途 |
| --- | --- | --- | --- |
| [**自定义主题**](plugins/neko-plugin-custom-theme/README.md) | `1.0.0` | `1.5.0` | 干净的外观底板，自由调配色、字体与界面质感；[跟做「和纸抹茶」](plugins/neko-plugin-custom-theme/docs/washi-matcha.md) |
| [**研发项目**](plugins/neko-plugin-dev-projects/README.md) | `2.0.7` | `1.7.0` | 告诉 Neko 目标就能创建项目。项目负责人可接手本机 Codex 会话里的工作，在独立会话中协调跨仓任务，汇报进展并整理验收依据。 |
| [**Git 协作**](plugins/neko-plugin-forge-collab/README.md) | `0.3.5` | `1.7.0` | 跟进 GitHub 和 GitLab 上的议题、合并请求、评审和自动检查。代码合入后，可以只提醒你，也可以按你的要求检查变更。 |
| [**Copilot 桌面端同步**](plugins/neko-plugin-copilot-sync/README.md) | `0.2.0` | `1.5.0` | 配套 Copilot Desktop 扩展，将 Neko 主会话与嵌套子会话原生双向同步到桌面端并支持按需导出 |
| [**苹果健康与健身记录**](plugins/neko-plugin-apple-health/README.md) | `0.7.3` | `1.4.0` | 同步 iPhone / Apple Watch 的健康与运动数据，提供趋势看板、恢复分析及每日/每周健康总结 |
| [**安卓健康与小米运动健康**](plugins/neko-plugin-health-connect/README.md) | `0.1.0` | `1.5.0` | 支持 Android Health Connect 与小米隐私中心导出包同步，提供 30 天恢复度评分、训练负荷与 7 日睡眠看板 |
| [**Bark iOS 推送**](plugins/neko-plugin-bark/README.md) | `0.2.1` | `1.3.0` | 通过 Bark 把待办、复盘、子任务状态与安全审批提醒直接推送到 iPhone / iPad |
| [**通用安卓多通道推送**](plugins/neko-plugin-notify/README.md) | `0.1.0` | `1.5.0` | 通过飞书、企微、钉钉、Server酱、PushDeer、ntfy、Gotify 或自定义 Webhook 向安卓手机发送结构化提醒与隧道上线通知 |
| [**接入自定义 AI 模型**](plugins/neko-plugin-custom-providers/README.md) | `0.2.2` | `1.3.0` | 接入 OpenAI / Anthropic 中转站、本地模型网关或独立 Codex 账号，灵活切换模型 |
| [**家庭主机远程连接**](plugins/neko-plugin-tunnel/README.md) | `0.2.2` | `1.5.0` | 用 Cloudflare Tunnel（含 Windows 管道日志适配）或 Tailscale 一键把家里的 Neko 映射到公网 HTTPS，上线自动通知新地址 |

安装「研发项目」或「Git 协作」前，请先将 Neko 升级到 1.7.0 或更高版本。

---

## Neko 插件能做什么

![Neko 插件五大基础能力全景](assets/plugin-overview.png)

安装插件后，Neko 可以在下面 5 个场景里自然扩展能力，同时由主程序统一守住安全与隐私边界：

1. **和主会话自然交流**：插件自带工具（Tools），聊到相关需求时按需调用，帮你查数据或执行操作；高风险写操作与联网前会自动请你审批。
2. **自带专属分析 Skill**：为 Neko 补充某个领域的专业分析流程（如健康恢复复盘、多项目协作），安装即用。
3. **融入日报 / 周报与夜间复盘**：自动把进展与关键指标写进每日/每周简报；经你主动开启后，还能参与夜间 Dreaming 跨领域分析。
4. **独立页面与数据看板**：既能在聊天中弹出简洁看板，也能拥有沙箱隔离的独立工作台，并一键带上下文回主聊继续提问（绝不代发消息）。
5. **自动同步、事件与提醒**：支持接收外部 Webhook 推送或订阅系统事件，完成后台静默同步，并在需要你处理时向手机发送提醒。

---

## 极简开发入门

> **提交 PR 前必读**：向本仓库提交插件新增或升级 PR 前，请先阅读 **[`docs/DEVELOPMENT.md`（PR 红线与提 PR 前自我评审清单）](docs/DEVELOPMENT.md#pr-红线与提-pr-前自我评审清单)** 并完成一次自我评审，提交时请如实勾选 [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md)。

### 5 条核心开发约定

1. **只走官方 SDK**：Python 插件入口继承 `neko_plugin_sdk.PluginBase`，所有出站请求走 `ctx.http`，禁止导入 `backend.*` 或裸用 `requests` / `httpx`。纯外观主题使用 `static_theme`，不带代码入口或权限。
2. **最小权限声明**：在 `plugin.json` 如实申报能力与网络范围，所有对话工具统一设为二级按需发现（`"exposure": "secondary"`）。
3. **摘要快读不阻塞**：日报/周报与 Dreaming 回调只读本地缓存（≤ 3–4 秒），严禁在回调里现拉慢速外网接口。
4. **工作台默认进沙箱**：独立页面默认使用 `sandbox_iframe` 隔离，通过 `HostBridge v1` 与宿主通信，源码放 `ui_src/`、编译产物放 `ui/`。
5. **配置精简、旧包不动**：设置页只展示主路径必填项（低频项折叠进 `advanced`）；发布新版本只递增版本号，不覆盖 `dist/` 中的历史归档。

### AI 一键开发 Prompt

将下方 Prompt 复制给 **Codex / Claude Code / Cursor**，填好需求并在本仓库目录运行：

```markdown
请在本仓库（Browallia/neko-plugins）中新建一个可发布的 Neko 插件。
开始写代码前，请先完整阅读 docs/DEVELOPMENT.md，严格遵循 Neko 1.4.0（Protocol v2.0）规范与安全红线。

### 我的插件需求
- 插件 ID：neko-plugin-<领域短名>
- 插件名称：<中文名称>
- 核心功能：<说明数据源、主聊工具、看板/工作台，以及是否接入日报/周报/Dreaming>

### 交付要求
1. 在 `plugins/<plugin-id>/` 实现插件：使用 `schema_version: "2.0"`、`min_pa_version: "1.4.0"`，入口继承 `neko_plugin_sdk.PluginBase`，外网请求统一走 `ctx.http`，工具全部声明为 `secondary`。
2. 如需摘要，实现本地快读的 `collect_digest(DigestRequest)` 并按规范声明 `digest.scopes` 与敏感度；如需独立工作台，默认采用 `sandbox_iframe` 并接入 `HostBridge v1`。
3. 补齐 `tests/` 契约测试、插件根目录 `README.md` 与用户教程 `docs/`（禁 SVG 与占位图）。
4. 运行 `python3 scripts/build_registry.py`、`--check`、`ruff` 与 `pytest` 直至全绿，严禁改动 `dist/` 已有历史归档。
```

### 常用本地校验与打包命令

新增或升级版本时先运行 `python3 scripts/build_registry.py` 生成归档与索引，再执行以下目录生成和校验命令（将 `/path/to/neko-agent` 替换为本机宿主目录）：

```bash
python3 scripts/build_catalog.py
python3 scripts/build_registry.py --check
python3 scripts/build_catalog.py --check
/path/to/neko-agent/.venv/bin/ruff check plugins scripts tests
PA_HOST=/path/to/neko-agent /path/to/neko-agent/.venv/bin/pytest -q
```

> 📖 **完整协议与字段细则**：请查阅 **[完整插件开发规范与协议文档 (docs/DEVELOPMENT.md)](docs/DEVELOPMENT.md)**（涵盖 Manifest 1.0/2.0 差异、全部能力与权限矩阵、`neko_plugin_sdk 1.4`、`DigestProvider` 三层隐私门禁、`HostBridge v1` 双向通信时序与发布规范）。

---

## 喵喵当铺 / Neko Bazaar 数据目录

[`catalog.json`](catalog.json) 是站点展示用的静态目录，不替代 `registry.json`。
条目顶层使用默认语言 `zh-CN`，`i18n.zh-CN` 和 `i18n.en` 各自包含完整展示字段。
名称、简介和分类维护在 [`scripts/catalog_metadata.json`](scripts/catalog_metadata.json)；
`docs_url` 指向配置指南，未指定时回退到插件 README。`readme_url` 始终指向插件 README。
作者与发行字段来自插件清单及安装索引；目录使用绝对下载地址，安装索引保留原相对路径。
`registry.json` 中的 `permissions` / `capabilities` 和目录中的双语权限说明仅供预览，安装确认仍以归档内的 `plugin.json` 为准。

不带 `--github-repo` 且不设置 `GITHUB_TOKEN` 时离线生成，下载量为 `null`。
使用 `python3 scripts/build_catalog.py --github-repo Browallia/neko-plugins` 或设置 `GITHUB_TOKEN` 可查询下载量；`--github-repo` 只指定统计仓库，不改变官方源码和下载链接。
统计为 GitHub Releases 中与当前或历史 `dist` 归档同名的资产下载次数之和，不含 Git 仓库直接下载，也不是安装次数；
无匹配资产或 API 查询失败时为 `null`，明确观测到零次时为 `0`。
`--check` 始终离线，核对源码、归档校验和及目录字段，只验证下载量的数据类型和语言间一致性，不重新取数。
`publish-catalog` 工作流将更新后的目录上传为 `neko-bazaar-catalog` artifact，不提交代码或部署站点。

## 许可证

本仓库采用 [MIT 协议](LICENSE)。
