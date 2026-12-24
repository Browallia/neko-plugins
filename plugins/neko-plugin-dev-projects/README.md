# 研发项目与桌面伴侣

本插件适用于 **Neko 1.4.0+**，通过宿主的工作台、插件 API、attention 和运行时接口提供项目管理与桌面会话联动。

插件不启动桌面应用、Copilot 服务或常驻 Node 进程。如需 Copilot 模型，请先启动并登录自己的 Copilot Responses 桥，确认 Neko 能找到 Codex CLI。若使用 ChatGPT.app 内置版本，可将宿主环境变量 `CODEX_BIN` 指向 `/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex`。

启用后在「项目」工作台查看会话、工作树与验收进度，也可以在主聊处理关注项目的决策卡。如需迁移，请先在高级设置中开启旧版数据库导入，再启用插件。仅在项目表为空时从旧版 `dev-projects/projects.sqlite3` 迁入项目数据到 `$AGENT_HOME/plugin_data/neko-plugin-dev-projects/projects.sqlite3`。不会接管旧版数据目录中的工作树。停用后保留插件数据，项目 API 返回 404。

- **问 Neko**：从战情室或单条待拍板门禁把短引用和建议草稿带回主聊。已有草稿不会被覆盖，也不会自动发送或处理门禁。
- **简报与 Dreaming**：日报、周报显示当前项目快照，并对同插件的摘要级提醒消重。Dreaming 默认启用，可在插件设置关闭；只提供项目、阻塞和冲刺负载计数，不附项目名称、路径或门禁正文。
- **开发**：在仓库根目录运行 `npm ci && npm run build:ui`，从 `ui_src/` 确定性构建 `ui/workbench.js` 与 `ui/workbench.css`。工作台仍为高信任同源 `trusted_esm`，项目聊天草稿使用宿主作用域存储。

## ChatGPT Desktop 协议桥

桌面客户端通过 `CODEX_CLI_PATH` 启动 `desktop_app_server.mjs`。需要 Node 24，无需安装 npm 包。以下变量须传给桌面应用进程，已启动的进程需要重新启动才会读取。请使用可信插件目录的绝对路径。

```sh
export CODEX_CLI_PATH="/absolute/path/plugins/neko-plugin-dev-projects/desktop_app_server.mjs"
export NEKO_REAL_CODEX_BIN="/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"
export NEKO_AGENT_URL="http://127.0.0.1:8000"
# 如果安装器未保留可执行位
test -x "$CODEX_CLI_PATH" || chmod u+x "$CODEX_CLI_PATH"
"$CODEX_CLI_PATH" --version
```

- 确保桌面进程的 `PATH` 包含 Node。原生 CLI 依次从 `NEKO_REAL_CODEX_BIN`、`PATH`、上述应用内路径寻找，跳过代理自身。宿主的 `CODEX_BIN` 仍须指向真实 CLI。非 `app-server` 命令直接交给原生 CLI。
- 默认连接本机 8000 端口，仅接受回环源。启用鉴权后通过环境变量 `NEKO_AGENT_TOKEN` 传入 Bearer 令牌，避免写入命令参数或仓库。插件离线时仍可使用原生模型。若启动时未连接，恢复服务后重启桌面应用。外部请求失败会返回错误，避免重复投递或把消息转发给其他引擎。战情室复用桌面原线程时，桌面桥流程即使 `SUBTASK_TIMEOUT=0` 也默认在 300 秒结束等待；正值配置最多 900 秒。审批、异常或超时后请在桌面窗口核实，插件不会自动重发。
- 新建会话时从原生模型列表选择 `neko/<引擎>/<模型>`。草稿选模仅在当前窗口生效，保留原生 `config.toml`。临时标题由原生模型生成。外部会话支持文本输入，调用宿主的只读评审模式，切换引擎请新建会话。
- 侧栏读取会遵循自动同步设置，自动隐藏已同步项目中标记隐藏的后台成员。主会话、等待处理或失败的成员保持可见。隐藏不影响按 ID 读取原生线程。
- 插件 API 位于 `/api/plugins/neko-plugin-dev-projects/api/projects`。通过 `GET /desktop-models` 和 `GET /desktop-sidebar` 获取模型和隐藏线程 ID。用 `POST /desktop-threads` 新建外部会话、`GET /desktop-threads` 列出会话、`GET /desktop-threads/{id}` 读取记录。向 `POST /desktop-turns` 提交 `thread_id` 和 `text`，按行读取 JSON 回执、增量和最终状态。历史记录保存在插件自有 SQLite。

## 诊断和同步

- **检测桌面端**读取 `/Applications/ChatGPT.app/Contents/Info.plist` 的版本。可在设置修改应用路径。
- **检测 Copilot 桥**（默认关闭）只读本地模型目录（默认 `~/.codex-copilot/models.json`），并请求回环桥的 `GET /health`（默认 `http://127.0.0.1:22690`）。健康响应须包含 `{"bridge":"codex-copilot","status":"ok"}`。检测不注册模型，也不会创建、覆盖或清理宿主的全局模型文件。需要路由到 Copilot 时，由宿主管理员按下节配置。
- **同步 Codex Squad**默认读取 `~/.codex/squads-v2`，插件设置 `codex_squads_dir` 优先于环境变量 `NEKO_CODEX_SQUADS_DIR`。同步时沿用项目删除标记和活跃项目筛选。项目及消息由插件私有 SQLite 管理。桌面 `state.json` 与 `STATE.md` 只读；Neko 中的拍板、验收与归档不回写桌面。同步时按桌面源版本和本地版本合并，较新的桌面快照可以更新本地项目状态。

## 手动配置

由宿主管理员在 `$AGENT_HOME/config.toml` 中配置。插件不改动此文件；启停插件不会影响宿主模型配置。

```toml
[runtimes.codex.provider]
name = "codex-copilot"
base_url = "http://127.0.0.1:22690"
model_catalog_json = "~/.codex-copilot/models.json"
http_headers = { "X-Codex-Copilot-Surface" = "codex" }
```

仅支持回环 HTTP 或 HTTPS。以上内容会作为公开参数传给 Codex，禁止在路径、URL 或名称中填写密钥。标头可省略，仅允许示例中的公开标头。相对目录文件路径以 AGENT_HOME 为基准。可见模型与原生目录合并，同名时采用自定义模型及其推理强度。路由偏好示例为「写代码用 codex copilot/gemini-pro」，请替换为目录中的实际 slug。

## MCP stdio

仅在需要项目工具的客户端配置中注册，使用 Node 24 运行。示例为 Codex TOML，路径替换为本机绝对路径。

```toml
[mcp_servers.neko_projects]
command = "node"
args = ["/absolute/path/plugins/neko-plugin-dev-projects/mcp_bridge.mjs"]
env_vars = ["NEKO_AGENT_URL", "NEKO_AGENT_TOKEN"]
```

默认连接 `http://127.0.0.1:8000`，仅接受回环源。若宿主开启鉴权，通过进程环境传入 Bearer 令牌，避免放进参数或提交配置。桥仅在客户端启动后处理逐行 JSON-RPC，不保存项目副本，不重试写请求。

调用 `tools/list` 查看 `neko_projects.squad_*` 参数。使用 Neko 原生 snake_case 字段。先用 `squad_list` 或 `squad_init` 获取项目 ID，再用 `squad_status(project_id)` 读取版本。修改状态、派单、合流和归档均须提供 `expected_revision`。HTTP 409 时重新读取项目并核对变更。消息和引导请求需提供客户端生成的 UUID `request_id`，重试同一请求时复用它。`squad_inspect` 读取指定槽位的文件 diff。`squad_close` 归档，只有用户明确授权移除记录时才用 `squad_delete`。
