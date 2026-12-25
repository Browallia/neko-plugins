<!-- {"title":"Git 外部协作与 Leader 跟进","trigger":"用户要求跟进外部 GitLab/GitHub Issue 或 MR/PR、委派给同事或同事的 Agent、查看未归属外部动态","executor":"main"} -->
当需要持续跟进外部 GitLab/GitHub Issue 或 MR/PR（包括委派给同事或外部 Agent 的任务）时：

1. 使用 `watch_external` 将链接绑定到当前项目 ID（默认 `establish_baseline=true`，避免回放历史评论）。
2. 收到外部增量事件批次后，作为本会话 Leader 按既定共识直接处理评审、回复或上游 SHA 同步；仅在涉及公共契约变更、新增跨仓需求、跨人冲突或超授权不可逆操作时停下来向用户拍板。
3. 严守防乒乓规则：对方仅回复「收到/继续」且无需新信息时保持静默；对方一次提出多个问题时逐条核对一次答全。
4. 处理完成后务必调用 `ack_events` 核销本批 `event_keys`，防止重复唤醒。
