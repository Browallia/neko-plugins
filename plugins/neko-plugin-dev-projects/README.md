# 研发项目

在主会话告诉 Neko “建一个项目，跟进网站和 SDK 升级，等两个仓库都通过测试后提醒我验收”。也可以打开「项目」，输入目标即可开始。普通对话和子任务无需先建项目。

- 在主会话询问进度、追加要求或暂停项目。点进项目可以直接和负责人讨论，查看任务、进展和验收依据。
- 在项目中点「Codex 会话」，粘贴本机原生会话 ID，就可以让负责人查阅并接手。也可在主会话说“请查阅 Codex 会话 <ID>，把它关联到发布检查项目”。不会自动续写原会话。
- 项目负责人会根据新消息和任务结果更新项目文档。询问进展或收到任务回执时，负责人会参考 Neko 提供的任务状态、最近活动和交付结果。任务执行结束后，仍需核对交付结果和项目验收依据。
- 「工作目录」是可选的查找起点。未填写时也能交办开发，负责人可以按需查找其他相关仓库。负责人会按任务选择仓库和起始分支，Neko 为每个代码写入任务创建独立工作树。
- 项目默认同步重要进展，可在主会话取消提醒。需要独立验收时可以说“等发布项目可以验收后，帮我独立核对测试依据”。普通编辑不会唤起主会话。
- 本版需要 Neko v1.8.1 或更高版本。请先升级宿主，再启用插件。离线归档与恢复后的关注同步需要 Git 协作 0.8.0 或更高版本。项目文档和会话保存在插件的自有数据目录下的 `projects-v2.sqlite3`。旧项目库和旧工作树保留在原处，新版不会导入或删除它们。
- 开发时在插件仓库根目录运行 `npm ci && npm run build:ui`。工作台使用 `trusted_esm`，仅安装来源可信的插件。

## 项目审批与 Git 协作

更新项目资料和增删普通 Git 关注无需逐次确认。收到动态后自动核对需要确认和宿主支持。外部动态和任务回执仅用于只读核对，不会继续派发任务。回复中途补充要求会停止旧回复。中断后若任务有变化，可以点「核对操作」查看相关消息。已提交的修改和已派发的任务仍会保留。

启用「Git 协作」后，已有 GitLab / GitHub 关注、合并请求评审反馈、检查结果与合并动态仍进入原项目会话。关注状态和回执通过插件间事件同步，不会把外部评论当作用户授权，也不会因重复轮询重跑同一变化。

## 本机数据与权限

- `runtime:repository` 允许通过宿主检查本机 Git 工作树。负责人可以按用户交办查看相关目录和任务工作树，读取分支、提交、修改状态。核对任务分支归属时使用去掉凭据的远程主机名与仓库路径。插件不能向该接口传入任意命令。
- `runtime:codex_history` 允许只读查阅本机 Codex 历史。按会话 ID 查阅时返回用户消息与最终回复。关联 Git 通知时只检查你填写的会话 ID。不要向不可信插件授予此权限。

## 会话读写范围

关联本机 Codex 会话只会读取历史，项目负责人在自己的会话里继续工作。只有另行指定原生会话作为 Git 动态接收目标时，才会通过宿主的 `ctx.runtime.run_turn` 携带原 `native_session_id` 续写该会话。关联项目不会自动开启此功能。

## ChatGPT Desktop 协议桥

桌面客户端通过 `CODEX_CLI_PATH` 启动 `desktop_app_server.mjs`。需要 Node 24，无需安装 npm 包。以下变量须传给桌面应用进程，已启动的进程需要重新启动才会读取。请使用可信插件目录的绝对路径。

```sh
export CODEX_CLI_PATH="/absolute/path/plugins/neko-plugin-dev-projects/desktop_app_server.mjs"
export NEKO_REAL_CODEX_BIN="/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"
export NEKO_AGENT_URL="http://127.0.0.1:<Neko 监听端口>"
# 如果安装器未保留可执行位
test -x "$CODEX_CLI_PATH" || chmod u+x "$CODEX_CLI_PATH"
"$CODEX_CLI_PATH" --version
```

- 确保桌面进程的 `PATH` 包含 Node。原生 CLI 依次从 `NEKO_REAL_CODEX_BIN`、`PATH`、上述应用内路径寻找，跳过代理自身。宿主的 `CODEX_BIN` 仍须指向真实 CLI。非 `app-server` 命令直接交给原生 CLI。
- 仅接受回环源。设置 `NEKO_AGENT_URL`，或通过 `PERSONAL_AGENT_HOME` 指向宿主数据目录以读取已记录的监听地址；不会猜测端口或从其他目录读取 `.env`。启用鉴权后通过环境变量 `NEKO_AGENT_TOKEN` 传入 Bearer 令牌，避免写入命令参数或仓库。插件离线时仍可使用原生模型。若启动时未连接，恢复服务后重启桌面应用。外部请求失败会返回错误，避免重复投递或把消息转发给其他引擎。
- 新建会话时从原生模型列表选择 `neko/<引擎>/<模型>`。草稿选模仅在当前窗口生效，保留原生 `config.toml`。临时标题由原生模型生成。外部会话支持文本输入，调用宿主的只读评审模式，切换引擎请新建会话。
- 插件 API 位于 `/api/plugins/neko-plugin-dev-projects/api/projects`。通过 `GET /desktop-models` 和 `GET /desktop-sidebar` 获取模型和隐藏线程 ID。用 `POST /desktop-threads` 新建外部会话、`GET /desktop-threads` 列出会话、`GET /desktop-threads/{id}` 读取记录。向 `POST /desktop-turns` 提交 `thread_id` 和 `text`，按行读取 JSON 回执、增量和最终状态。历史记录保存在插件自有 SQLite。

## 诊断和同步

- **查看 ChatGPT 版本**读取 `/Applications/ChatGPT.app/Contents/Info.plist` 的版本。自动读取默认关闭，可在设置中主动开启并修改应用路径。
- **检查 Copilot 连接**（默认关闭）只读本地模型目录（默认 `~/.codex-copilot/models.json`），并请求回环桥的 `GET /health`（默认 `http://127.0.0.1:22690`）。健康响应须包含 `{"bridge":"codex-copilot","status":"ok"}`。检测不注册模型，也不会创建、覆盖或清理宿主的全局模型文件。需要路由到 Copilot 时，由宿主管理员按下节配置。

## 手动配置

由宿主管理员在 `$AGENT_HOME/config.toml` 中配置。插件不改动此文件；启停插件不会影响宿主模型配置。

```toml
[runtimes.codex.provider]
name = "codex-copilot"
base_url = "http://127.0.0.1:22690"
model_catalog_json = "~/.codex-copilot/models.json"
http_headers = { "X-Codex-Copilot-Surface" = "codex" }
```

仅支持回环 HTTP 或 HTTPS。以上内容会作为公开参数传给 Codex，禁止在路径、URL 或名称中填写密钥。标头可省略，仅允许示例中的公开标头。相对目录文件路径以 AGENT_HOME 为基准。可见模型与原生目录合并，同名时采用自定义模型及其推理强度。需要指定模型时，请使用你的目录中列出的标识。

## MCP stdio

仅在需要项目工具的客户端配置中注册，使用 Node 24 运行。示例为 Codex TOML，路径替换为本机绝对路径。

```toml
[mcp_servers.neko_projects]
command = "node"
args = ["/absolute/path/plugins/neko-plugin-dev-projects/mcp_bridge.mjs"]
env_vars = ["NEKO_AGENT_URL", "NEKO_AGENT_TOKEN"]
```

与桌面协议桥使用同样的回环地址与令牌配置。桥仅在客户端启动后处理逐行 JSON-RPC，不保存项目副本，不重试写请求。

调用 `tools/list` 查看工具参数。用 `create_project` 创建项目，`list_projects` 查询项目，`inspect_project` 获取详情。使用 `send_project_message` 追加要求。用 `update_project` 更新文档，`control_project` 暂停项目、继续运行、归档或恢复已归档项目。修改时提供当前 `expected_revision`，遇到 HTTP 409 请先重新读取项目。重试创建或发消息时复用同一 UUID `request_id`。

## 本地接口

项目接口位于 `/api/plugins/neko-plugin-dev-projects/api/projects`：

- `GET` 列出项目，任务只含编号和状态。`POST` 提交 `goal`、`request_id`，可附 `title`、`document` 和工作目录列表 `workdirs`。
- `GET /{id}?workdir=绝对路径` 按需查看指定目录和直接子目录，结果不含会话和文件内容。主会话可用 `update_project` 和最新的 `expected_revision` 整体替换 `workdirs`，传空列表解除全部关联。
- `GET /{id}` 读取项目和任务。`PATCH /{id}` 提交 `expected_revision` 和要修改的字段，或 `action`（`pause`、`resume`、`archive`、`unarchive`）。恢复已归档项目时只传版本和动作。遇到 409 先重读，不能直接覆盖。
- 列表支持行内归档和恢复。「整理」使用 `POST /archive` 批量归档。`items` 包含 1 至 50 个不同项目，每项提供 `project_id` 和 `expected_revision`。返回的 `archived` 包含已归档的项目编号，`skipped` 逐项说明哪些项目正在运行或有变化。
- 归档会停止 Git 关注，未处理的消息不再回复，已派发的后台任务不会自动停止。恢复后可继续对话和编辑文档，旧消息不会重新处理，Git 关注需要重新添加。
- `GET /{id}/messages` 返回本项目的会话。`POST /{id}/messages` 提交 `text` 和 `request_id`。每次请求生成一个 UUID，重试同一次创建或发消息时使用原编号。

如需独立的本机 MCP 客户端，可用 Node 24 启动插件目录中的 `mcp_bridge.mjs`。通过进程环境提供回环地址 `NEKO_AGENT_URL` 和 `NEKO_AGENT_TOKEN`，不要把令牌放进启动参数。仅在可信的个人客户端使用，不要挂载到执行任务的进程中。
