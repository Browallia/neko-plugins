# Git 协作（`neko-plugin-forge-collab`）

将 **GitLab / GitHub** 的 Issue、PR/MR、评论评审与 CI 状态接入 Neko，连接账号后可手动检查。开启「后台检查新动态」后，插件会按设定间隔检查并汇总动态，通知对应会话。

使用含 `continuation:signal` 的 Neko 构建。在普通会话和项目里都可以关注议题、PR 或 MR。普通会话默认提醒一次，项目默认持续跟进。明确授权的后续动作只执行一次。同一个对象只能由一个会话负责。

插件版本 0.7.4，需要 Neko 1.7.0 或更高版本。后台检查依赖运行 Neko 的设备保持在线。睡眠期间无法获取新消息，唤醒后会补查到期的关注项。长评审只提供摘录，完整内容请打开原文。

还没关联会话的新提及、评审请求和他人指派会分批交给主会话。支持分析的 Neko 可根据这些信息和已有对话安排只读任务。处理后通知仍留在「Git 协作」设置的「查看 Git 收件箱」中。没有自动分析功能的旧版 Neko 仍发送普通摘要。

在「高级设置 → 事件处理策略」中，可为主会话持续关注的七类动态选择「分析 / 可派任务」「仅发通知」或「静默忽略」。默认仅通知合入、关闭、本人提交和 CI 通过或等待手动运行；默认分析他人提交或关联的新 PR/MR、他人评论和提及、CI 失败和合并冲突。纯提醒关注不会进入分析，仍可按类型静音。一次性等待（包括合入后继续）和项目、线程的跟进方式不受这些设置影响。

手动打开收件箱后可按议题或合并请求分别处理。在支持确认后跟进的 Neko 版本中，选择「在当前对话先做只读评审」，主助手会根据通知摘录分析风险并给出建议。这个选项不依赖「研发项目」插件。不支持评审摘录的旧版宿主不显示此选项。

## 设计定位

- **不增加同事负担**：对方不需要安装插件、打特定标签或按固定格式回复，正常使用 GitLab / GitHub 即可协作。
- **无变化不消耗模型额度**：GitLab 和 GitHub 按 `(forge, host)` 并行轮询，全部只读请求经宿主 `ctx.http`，通过 `ETag / If-None-Match` 和增量游标跳过未变更对象；单个平台失败不影响另一平台。
- **不漏通知、不反复打扰**：
  - 同时检查通知收件箱（`@mention`、Review 请求、合并冲突）与已绑定 Issue/PR 的完整讨论（含代码行评审），**即使对方未 `@` 你也能收到**；
  - 委派的 GitLab Issue 产生多个同仓库交付 MR 时自动跟进；GitHub 的普通评论、代码行评审和 PR Review 使用独立游标，并按 head SHA 汇总 Checks；
  - 首次绑定只记录当前位置，不重复推送历史评论；
  - 三态投递队列（`pending -> delivered -> done`，未确认不丢事件）+ 同会话合并发送 + 单飞排队 + 重试上限；
  - 自动忽略本人评论、同一条流水线的重复轮询不会重复提醒，防止来回触发循环。
- **清晰的处理边界**：按跟进类型（`own_pr` / `delegate` / `dependency` / `mention_only`）过滤事件并附带简明提示；外部写操作仍需在用户授权范围内执行。

新版宿主可预取评审资料，其中包括最新评论的作者、时间、链接，以及分页或节选是否导致资料不完整。GitHub 还支持按本批提交增量预取文件变更及同提交的检查结果。强推或比对不可用时退到当前提交或 PR 摘录，覆盖范围随资料返回。高级设置可指定只需提醒的路径模式；默认不过滤，不因无法取得完整比对而跳过评审。

## 核心模块

1. `forge/types.py`：`WorkRef`、`ItemSnapshot`、`NoteItem`、`InboxEntry`、`ForgeEvent`、`PeerStatus`、`ForgeSource`、`PeerPresence` 数据结构与协议定义，无 I/O。
2. `forge/sources.py`：`GitLabSource`、`GitHubSource` 与可选外部看板适配器 `AiOrgPresence`（只读、TTL 缓存、异常降级）。
3. `forge/store.py`：在原 `forge_collab.sqlite3` 上增量升级。`forge_watches` 保存对象、意图和游标，`forge_branch_watches` 保存待升级分支，`forge_events` 是投递队列，`forge_meta` 保存收件箱水位、归档标记与按会话记录的 `woke_intents`。
4. `forge/sensor.py`：按意图过滤，直接通知强制刷新并在缺失对应评论时保留收件箱提醒。按归属合并发送，同一意图首次附完整准则，后续只附一行。
5. `plugin.py`：插件入口，发布 `forge_collab.batch_ready` 与 `forge_collab.watches_updated`，接收 `dev_projects.delivery_settled`（`accepted` 表示项目已保存、`done` 表示线程处理完成、`failed` 重试、`archived` 停用目标及其分支订阅）。未送达的批次在重试次数用尽后可从 Git 收件箱重新投递。

## 可选外部状态看板（`PeerPresence`）

外部任务看板**不是必需依赖**，而是可选的只读状态补充：
- 不配置时，通用 GitLab / GitHub 协作 100% 正常工作；
- 配置后，提供三项辅助能力：对方正在 `running`/`queued` 时抑制重复提醒、捕获未触发 Todo 的 `hold` 状态、在提醒末尾附 1 行当前处理状态。
- 看板地址与访问口令严格分离，口令存入宿主 `SecretStore`（0600 权限 + 全局脱敏）。

## 安全边界

自建 GitLab 和 GitHub Enterprise 的域名由用户填写，可能位于公司内网。因此插件声明 `network:outbound:*` 和 `network:private`，不能只放行 github.com。安装或更新时涉及 L2 高风险权限审批。只填写可信服务地址并使用只读令牌。关闭自建服务不会自动缩小清单声明的权限。


- 同步检查严格只读，仅需最小只读权限（GitLab `read_api` / GitHub `notifications` + `repo` 只读）；
- 所有外部写操作由被唤醒的主会话在用户显式授权范围内执行；
- 凭据与可选口令不落入 SQLite 数据库、事件正文或日志。
