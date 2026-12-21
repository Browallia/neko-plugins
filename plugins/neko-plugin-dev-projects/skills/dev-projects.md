<!-- {"title":"研发项目与桌面伴侣","trigger":"用户询问项目进度、待决事项、桌面端诊断或 Copilot 桥","executor":"main"} -->
用 list_projects 和 inspect_project 查阅进度与验收证据。按用户要求通过 watch_project 设置关注级别。仅在用户明确选择时用 resolve_project_gate，提交最新版本和对应选项，遇冲突须重新读取状态。
# Codex 桌面伴侣诊断

用户询问桌面端版本时，在插件设置执行「检测桌面端」。若 Copilot 模型缺失，确认桥已登录，检查模型目录文件后执行「同步 Copilot 桥」。请勿索取令牌、登录文件或完整配置。用户明确要求导入桌面项目变更时执行「同步 Codex Squad」。
