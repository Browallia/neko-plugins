# Git 协作与外部跟进（`neko-plugin-forge-collab`）

将 **GitLab / GitHub** 的 Issue、PR/MR、评论评审与 CI 状态接入 Neko，成为本地项目主会话（Leader）的异步外部协作总线。

## 设计定位

- **零同事协作成本**：不需要对方安装任何插件、打特定标签或写固定格式，正常使用 GitLab / GitHub 即可与你的本地 Agent 异步接力。
- **零 LLM 静默感知**：纯代码异步 HTTP 增量感知（复用 `httpx.AsyncClient` 连接池、`ETag / If-None-Match` 条件请求与两级剪枝，不循环 fork CLI 子进程），无变化时零模型消耗，断网自动指数退避。
- **不漏球、不反复**：
  - 同时监听收件箱（`@mention` / Review 请求 / `unmergeable`）与已绑定 Issue/PR 的完整讨论线程（含行内代码评审），**即使对方没 `@` 你也能感知**；
  - 1 张 Issue 裂变出多个同仓交付 MR/PR 时自动顺藤追踪；
  - 冷启动基线（首次绑定只记高水位，不回放历史洪水）；
  - 两段式游标（`pending -> delivered -> done`，未核销不吞事件）+ 同项目合批 + 单飞排队 + 最大补投上限；
  - 自动忽略自己账号发出的评论、同一 `head_sha` 不重复唤醒，防乒乓死循环。
- **Leader 自治，最小打扰**：唤醒对应项目主会话按既定共识直接处理评审、回复与上游 SHA 同步，仅在涉及公共契约变更、跨人权衡或超授权操作时交给你拍板。

## 核心原语与模块

1. `forge/types.py`：`WorkRef`、`ItemSnapshot`、`NoteItem`、`InboxEntry`、`ForgeEvent`、`PeerStatus`、`ForgeSource`、`PeerPresence` 纯原语定义，零 I/O。
2. `forge/sources.py`：`GitLabSource`、`GitHubSource` 与可选旁路 `AiOrgPresence`（只读、TTL 缓存、全容错降级）。
3. `forge/store.py`：2 张极简 SQLite 表（`forge_watches`、`forge_events`）与元数据高水位表 `forge_meta`，无复杂业务状态机。
4. `forge/sensor.py`：零 LLM 增量感知、自动扩圈、防乒乓过滤、旁路在忙抑制与静默 `hold` 补漏、同项目合批投递。
5. `plugin.py`：Neko 1.2.0 插件入口，通过宿主事件总线发布 `forge.batch_ready`（可被 `neko-plugin-dev-projects` 等项目插件解耦订阅）并兼容宿主 `attention` 收件箱独立运行。

## 旁路观察源（`PeerPresence`）定位

旁路看板（如团队内部 AI Org 任务页）**不是主协作协议**，而是可选只读的 `PeerPresence` 提示源：
- 不配置时，通用 GitLab / GitHub 协作 100% 正常工作；
- 配置后，提供三项增强：对方正在 `running`/`queued` 时抑制重复催单、捕获未触发 Todo 的静默 `hold`、在唤醒事件包末尾附 1 行在忙态摘要。
- 看板地址与访问口令严格分离，口令存入宿主 `SecretStore`（0600 权限 + 全局脱敏）。

## 安全边界

- 感官层严格只读，仅需最小只读权限（GitLab `read_api` / GitHub `notifications` + `repo` 只读）；
- 所有外部写操作由被唤醒的主会话在用户显式授权范围内执行；
- 凭据与可选口令不落入 SQLite 数据库、事件正文或日志。
