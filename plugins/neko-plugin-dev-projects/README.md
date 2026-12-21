# 研发项目与桌面伴侣

在 Neko 插件设置中启用。插件不启动桌面应用、Copilot 服务或常驻 Node 进程。请先启动并登录自己的 Copilot Responses 桥，确认 Neko 能找到 Codex CLI。若使用 ChatGPT.app 内置版本，可将宿主环境变量 `CODEX_BIN` 指向 `/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex`。

启用后在「项目」工作台查看会话、工作树与验收进度，也可以在主聊处理关注项目的决策卡。首次启用会将旧版或旧主库的项目数据迁入 `$AGENT_HOME/plugin_data/neko-plugin-dev-projects/projects.sqlite3`。前端工作台源码位于 `ui_src/`，由 `node scripts/build_dev_projects_ui.mjs` 确定性打包为 `ui/workbench.js` 与 `ui/workbench.css`。停用后保留插件数据，项目 API 返回 404。

## 诊断和同步

- **检测桌面端**读取 `/Applications/ChatGPT.app/Contents/Info.plist` 的版本。可在设置修改应用路径。
- **同步 Copilot 桥**检查本地模型目录（默认 `~/.codex-copilot/models.json`）和桥的 `GET /health`（默认 `http://127.0.0.1:22690`）。若使用独立的 bridgeHome，请将目录文件改为其下的 `models.json`。健康响应须包含 `{"bridge":"codex-copilot","status":"ok"}`。启用或更改配置时也会检测。成功后原子注册到 `$AGENT_HOME/runtime/codex_provider.json`，权限为 0600。检测失败或禁用会撤销本实例注册。修复后再次点击同步。
- **同步 Codex Squad**调用 Neko 的 Codex 自动同步逻辑，沿用项目删除标记和活跃项目筛选。项目及消息由 Neko SQLite 管理。

## 手动配置

也可直接在 `$AGENT_HOME/config.toml` 中配置。手写配置优先，禁用插件不会删除手写配置。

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
