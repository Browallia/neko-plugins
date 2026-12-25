# Git 协作与外部跟进（`neko-plugin-forge-collab`）

将 **GitLab / GitHub** 的 Issue、PR/MR、评论评审与 CI 状态接入 Neko，成为本地项目主会话（Leader）的异步外部协作总线。

## 设计定位

- **零同事协作成本**：不需要对方安装任何插件、打特定标签或写固定格式，正常使用 GitLab / GitHub 即可与你的本地 Agent 异步接力。
- **零 LLM 静默感知**：GitLab 和 GitHub 按 `(forge, host)` 并行轮询，全部只读请求经宿主 `ctx.http`，使用 `ETag / If-None-Match` 和游标剪枝。单源失败不阻塞另一源。
- **不漏球、不反复**：
  - 同时监听收件箱（`@mention` / Review 请求 / `unmergeable`）与已绑定 Issue/PR 的完整讨论线程（含行内代码评审），**即使对方没 `@` 你也能感知**；
  - 委派的 GitLab Issue 裂变出多个同仓交付 MR 时自动跟进；GitHub 的普通评论、行内评论和 PR Review 各有独立游标，另按 head SHA 汇总 Checks；
  - 冷启动基线（首次绑定只记高水位，不回放历史洪水）；
  - 两段式游标（`pending -> delivered -> done`，未核销不吞事件）+ 同项目合批 + 单飞排队 + 最大补投上限；
  - 自动忽略自己账号发出的评论、同一 `head_sha` 不重复唤醒，防乒乓死循环。
- **Leader 自治，最小打扰**：唤醒对应项目主会话按既定共识直接处理评审、回复与上游 SHA 同步，仅在涉及公共契约变更、跨人权衡或超授权操作时交给你拍板。

## 核心原语与模块

1. `forge/types.py`：`WorkRef`、`ItemSnapshot`、`NoteItem`、`InboxEntry`、`ForgeEvent`、`PeerStatus`、`ForgeSource`、`PeerPresence` 纯原语定义，零 I/O。
2. `forge/sources.py`：`GitLabSource`、`GitHubSource` 与可选旁路 `AiOrgPresence`（只读、TTL 缓存、全容错降级）。
3. `forge/store.py`：在原 `forge_collab.sqlite3` 上增量升级。`forge_watches` 保存对象、意图和游标，`forge_branch_watches` 保存待升级分支，`forge_events` 是投递队列，`forge_meta` 保存收件箱水位、归档标记与按会话记录的 `woke_intents`。
4. `forge/sensor.py`：按意图过滤，直接通知强制刷新并在缺失对应评论时兜底。按归属合批，同一意图首次附完整准则，后续只附一行。
5. `plugin.py`：Neko 1.4.0 插件入口，发布 `forge_collab.batch_ready`，接收 `dev_projects.delivery_settled`（`done` 核销、`failed` 重试、`archived` 停用目标及其分支订阅）。未路由的批次回退到宿主 `attention`。

## 旁路观察源（`PeerPresence`）定位

旁路看板（如团队内部 AI Org 任务页）**不是主协作协议**，而是可选只读的 `PeerPresence` 提示源：
- 不配置时，通用 GitLab / GitHub 协作 100% 正常工作；
- 配置后，提供三项增强：对方正在 `running`/`queued` 时抑制重复催单、捕获未触发 Todo 的静默 `hold`、在唤醒事件包末尾附 1 行在忙态摘要。
- 看板地址与访问口令严格分离，口令存入宿主 `SecretStore`（0600 权限 + 全局脱敏）。

## 安全边界

- 感官层严格只读，仅需最小只读权限（GitLab `read_api` / GitHub `notifications` + `repo` 只读）；
- 所有外部写操作由被唤醒的主会话在用户显式授权范围内执行；
- 凭据与可选口令不落入 SQLite 数据库、事件正文或日志。
