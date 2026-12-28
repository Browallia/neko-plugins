# neko-plugin-copilot-sync

零侵入衔接本地 Neko 与 **GitHub Copilot Desktop** 官方 `Canvases` 侧栏同步面板：

- 汇总 `$AGENT_HOME/native/copilot` 隔离目录内的 Copilot 会话与用量，不污染 `~/.copilot/session-state`；
- 内置官方 `@microsoft/copilot-sdk` Canvas 扩展文件，一键安装或更新到 `~/.copilot/extensions/neko-copilot-sync/`；
- 支持将单条重要会话按需转正导出，在终端或 Copilot Desktop 中通过 `copilot --resume=<session_id>` 接管。
