# Bark iOS 推送

当前版本需要 Neko PA 1.5.0 或更新版本。

1. 在 iPhone 安装 Bark、允许系统通知，并从 Bark 首页复制 Device Key。
2. 在 Neko 左侧导航进入「插件 → 插件市场」，从官方插件市场安装 Bark；也可添加官方 [`registry.json`](https://raw.githubusercontent.com/Browallia/neko-plugins/main/registry.json) 作为安装源。安装后默认停用，请先核对 SHA-256 指纹和 L2 外部写入权限，再保存 Device Key 并启用。可使用默认的 `https://api.day.app` 或自建 HTTPS Bark 服务。本机回环服务也支持 HTTP。
3. 点击「发送测试推送」，确认 Bark 接收请求且 iPhone 收到系统通知。
4. 在主聊输入「现在给我的 iPhone 发一条测试提醒」。自动推送可在「自动推送事件」中选择。完成提醒默认只发耗时至少 30 秒的子任务，待办提醒随每日早报触发。

免打扰按 Neko 服务所在机器的时区计算。手动发送、测试推送和安全审批可在免打扰时段发送。所选事件的摘要和手动通知正文会经配置的 Bark 服务器发送。

卸载会删除插件包和凭证，保留非敏感配置。可从官方插件市场或同一 `registry.json` 重新安装，复核当前指纹和 L2 外部写入权限，并重新填写 Device Key。插件列表和详情中的开关都可即时启停。停用会移除 Hook 和 Agent 工具、取消待处理推送，并保留配置和凭证。

事件优先沿用宿主 `dedup_key`，缺失时按事件和业务 ID（任务含尝试次数）回退。宿主负责持久化去重；回执 `status` 区分 `sent`、`deduplicated`、`quiet_hours_suppressed`（`suppressed_by` 为 `host` 或 `plugin`）与 `failed`。免打扰不是成功送达，插件不另建补发队列。

`send_ios_notification` 会向外部服务发送内容，声明为 L2 外部写入工具。升级时宿主可能要求重新确认权限；请核对接收设备和服务地址。
