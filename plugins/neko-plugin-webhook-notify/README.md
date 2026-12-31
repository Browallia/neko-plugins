# 多通道 Webhook 推送（Multi-Channel Webhook Notify）

`neko-plugin-webhook-notify` 0.1.0 · Neko 1.5.0+。支持飞书、企业微信、钉钉、Server酱、PushDeer、ntfy、Gotify 和通用 Webhook。安装与使用见[配置指南](docs/index.md)。

## 通知与重试

1. `on_event()` 过滤未订阅事件和普通短任务。事件名与完整事件标识（含轮次或到期时间）生成固定长度的去重键，标题和正文先脱敏再限长。每条逻辑通知只调用一次 `ctx.deliver_with_dedup(self, message)`，不把通道信息或摘要哈希拼入消息。支持门禁的宿主统一处理聊天流、晨报、内容去重和每日配额；不同标识的相同内容仍可能被宿主合并。
2. 宿主通道 `webhook_multi_notify` 的 `send()` 不再调用门禁。通过插件免打扰检查后，并发发往 `primary_channel` 与 `enabled_channels` 的去重并集。可选分类标签仅用于外发。状态卡记录各通道最近一次实际请求的结果。
3. 任一通道失败即返回 `ok=False`，不自行定时重发。宿主重试同一通知时，插件按稳定键跳过已成功目标；空键或每次变化的 `host-gate:` 键使用消息内容和标识字段匹配。并发重试共享同一次发送，取消任一等待者不会中断发送或丢失回执。仅在内存中保存部分成功记录（最多 512 条，自上次部分成功起 30 分钟），全部成功即移除。配置变更或卸载清空记录，卸载时等待在途请求结束。手动测试与二级工具 `send_notification` 每次独立发送，不读取或写入重试缓存。

**熔断取舍**：无效的工具名或跳转链接会在发送前分别返回 `skipped=invalid_tool` 或 `skipped=invalid_input`，不计入宿主失败次数。为了保留失败目标的重试机会，部分成功仍计为整次失败。多通道中若有一个持续不可达，经 `host.notify_user()` 等路径连续 5 次部分失败可能触发宿主熔断（`degraded`），影响其他正常通道。请及时修复或停用故障通道。

## 权限与验证

`channels.py` 通过 `ctx.http` 发送请求。`network:outbound:*` 用于用户指定的 HTTPS 服务，`network:private` 和 `network:loopback` 仅用于显式配置的自建端点。凭证和 Webhook 地址以 `x-secret` 字段经 `secrets:own` 保存。跳转链接仅支持无内嵌凭证的 HTTP 或 HTTPS 地址。

在仓库根目录设置 `PA_HOST` 和隔离的 `PERSONAL_AGENT_HOME`，运行 `pytest -p no:asyncio -q tests/test_webhook_notify.py tests/test_sdk_boundary.py`。发布前按[开发规范](../../docs/DEVELOPMENT.md)检查归档和索引。
