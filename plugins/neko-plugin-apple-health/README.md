# 苹果健康与健身记录

将 iPhone 上的健康与体能训练记录推送到自托管 Neko PA 0.8.0，或在宿主上导入 Apple Health 的历史归档。插件使用自己的 SQLite 数据库，提供六个只读 Agent 工具。

## 安装与设置

从 0.1.0 升级且继续使用原有 Webhook 时，请将「同步方式」切回「直连 Webhook」。原有地址、令牌及历史记录可继续使用。

1. 在 Neko PA 的「插件 → 安装外部插件」中选择仓库本地路径或 `registry.json`。选中 `neko-plugin-apple-health`，确认指纹及权限后启用。
2. 在插件页选择同步方式，打开「图文配置教程」，或从[教程概览](docs/index.md)选择方案。

使用直连 Webhook 时：

1. 选中「直连 Webhook」，填写 HTTPS 公网源地址并保存。
2. 点击「生成同步令牌」，从操作提示复制新令牌到插件的「同步令牌」字段并保存。保存后用新令牌更新手机端。「诊断详情」中的同步 URL 和二维码只包含地址。
3. 设置记录使用的 IANA 时区，例如 `Asia/Shanghai`。接收端将带偏移的时间戳转换至该时区后归日。快捷指令和 HAE 也可在请求顶层提供 `timezone`。
4. 手机端向以下路径发起 POST，请求头为 `Content-Type: application/json`，凭证用 `Authorization: Bearer <同步令牌>` 或 `X-Plugin-Token: <同步令牌>`。

   ```text
   /api/plugins/neko-plugin-apple-health/webhooks/ingest
   ```

## iOS 快捷指令

1. 打开「快捷指令」，新建快捷指令。添加「当前日期」和「格式化日期」，自定义为 `yyyy-MM-dd`。测试前也可以用固定日期。
2. 添加「查找健康样本」，将类型设为「步数」，限制样本时间为所同步日期。提取数值并求和。按需添加活动能量、静息心率，或者使用「查找体能训练」获取训练时间、时长与距离。首次运行时授权读取所选项目。
3. 添加「字典」，用格式化日期设定 `date`，在子字典 `metrics` 中填累计步数等指标。睡眠与训练是可选字段。日期与时区使用同步对象的本地设置。
4. 添加「获取 URL 内容」，选择 POST 及 JSON 请求体，传入字典并配置同步令牌头。首次手动运行，查看返回的 `ok`、`metrics_upserted`、`workouts_upserted` 和 `sleep_upserted`。随后可测试「起床闹钟停止」或「体能训练结束」自动化，先在解锁状态验证 HealthKit 授权。

```json
{
  "schema": "neko_simple_v1",
  "date": "2026-12-18",
  "timezone": "Asia/Shanghai",
  "metrics": {"steps": "8420", "active_energy_kcal": 465.2, "resting_heart_rate": 56},
  "sleep": {
    "start_at": "2026-12-17T23:35:00+08:00",
    "end_at": "2026-12-18T07:10:00+08:00",
    "total_hours": 7.25
  },
  "workouts": [{
    "workout_type": "running",
    "start_at": "2026-12-18T07:40:00+08:00",
    "end_at": "2026-12-18T08:15:00+08:00",
    "duration_sec": 2100,
    "distance_km": 6.2,
    "active_energy_kcal": 410
  }]
}
```

## Health Auto Export

1. 在应用中创建 REST API 自动化，选择 JSON，指定需要的健康指标与体能训练。将目标 URL 设为同步地址，可追加 `?format=hae`。配置 `Authorization` 或 `X-Plugin-Token` 请求头，再执行一次手动同步。
2. 指标支持 `{"data":{"metrics":[{"name":"step_count","units":"count","data":[{"qty":8420,"date":"2026-12-18 00:00:00 +0800"}]}],"workouts":[]}}` 结构。转换包括英里到公里、磅到千克、千焦到千卡和分钟到秒。累计指标建议以用户本地自然日聚合；也可发送当天的多个分时统计。若时段数据分成多个请求，每次发送该日截至当时的完整数据。
3. 省略 `format` 时会根据 `schema` 或 `data` 识别。显式值支持 `auto`、`simple`、`hae`，`neko_v1` 是快捷指令 JSON 的别名。单请求上限 2 MiB，每分钟最多 60 次。完整重传在 24 小时内返回 `duplicate: true`。格式或业务校验错误可能通过 HTTP 200 返回 JSON `ok: false`，自动化应检查该字段。数据库写入繁忙时还会返回 `retryable: true`，可稍后重发原请求。

## 与 Tunnel 一起使用

启用 Tunnel 后，将其固定 HTTPS 源地址填入本插件的「Webhook HTTPS 源地址」。手机用状态卡片展示的地址同步。Cloudflare Named Tunnel 若启用了 Access，可为该插件的 Webhook 路径单独配置放行，继续使用插件令牌鉴权。Tailscale Serve 需要手机加入同一 tailnet。Quick Tunnel 的临时域名变更后需更新手机端 URL。

## 历史导入与健身目标

1. 在 iPhone「健康 → 头像 → 导出所有健康数据」导出，将文件复制到 Neko PA 所在主机。填写该机的绝对路径并点击「导入本地 XML/ZIP」。
2. 状态卡片与 `health_sync_status` 显示扫描数量和结果。插件流式解析 UTF-8 XML，使用磁盘临时库聚合，解析成功后分批提交。写入阶段中断时，已提交的数据会保留，可重新导入同一文件完成剩余写入。ZIP 只读取其中唯一的 `export.xml`，检查所有成员路径，不解压任何成员到宿主路径。归档申报总大小及实际读取的 XML 均限 2 GiB。
3. 睡眠摘要按本地醒来日记录。分期导入会合并同类重叠区间，总睡眠使用睡眠区间的并集。Apple 原始归档不包含健康 App 的设备优先级规则，来自多设备的重叠累计指标可能与健康 App 显示值不同。
4. 在设置中选择目标类型、目标值和启用状态，再点击「应用健身目标」。Agent 的 `health_manage_goals` 负责查询。训练记录按归一化类型、起始分钟和时长分钟去重，有原生 UUID 时也用于匹配。

## 本地联调

在已安装并启用插件的本机实例上运行。使用一次性测试令牌和模拟数据，测试日期可换成当天。

```bash
read -rs -p '同步令牌 ' health_token
curl -fsS 'http://127.0.0.1:8000/api/plugins/neko-plugin-apple-health/webhooks/ingest?format=simple' \
  -H "Authorization: Bearer ${health_token}" \
  -H 'Content-Type: application/json' \
  --data '{"date":"2026-12-18","timezone":"Asia/Shanghai","metrics":{"steps":8420}}'
unset health_token
```

在 Neko 中查询 `health_get_summary`，设置 `start_date` 和 `end_date` 都为 `2026-12-18`，期望当日步数为 8420。历史查询与当日统计使用相同数据库。

## Agent 工具

| 工具 | 返回信息 |
| --- | --- |
| `health_get_summary` | 最多 90 天的每日指标、总量、日均值及区间前 30 天基线 |
| `health_list_workouts` | 近期训练明细，可按日期与类型筛选 |
| `health_training_trends` | 按周或月统计训练次数、距离、时长和消耗，周视图含目标进度 |
| `health_recovery_analysis` | 睡眠分期、静息心率、HRV、训练负荷和参考恢复评分 |
| `health_manage_goals` | 健身目标、数值和启用状态 |
| `health_sync_status` | 上次同步、各来源统计、历史覆盖和本次导入状态 |

数据库位于宿主分配的插件数据目录下的 `apple_health.db`。令牌由宿主的独立凭证存储管理。

## 出站拉取同步

在 PA 插件页选择同步方式，再点「图文配置教程」，或从[教程概览](docs/index.md)开始。可同时启用两种出站来源。自动拉取默认每 15 分钟运行，设为 0 时可手动点击「立即拉取同步」。较大的积压会分批处理。

- **Reverse-Bark**。参考 [Worker 部署模板](templates/reverse-bark-worker/README.md)，用插件动作生成一对独立令牌。把 Worker 源地址和 `PULL_TOKEN` 配给 PA，手机把 JSON POST 到 `/push`，鉴权头使用 `PUSH_TOKEN`。Health Auto Export 使用 `/push?format=hae`。中继正常消息在本地提交后才确认删除，无效消息记录错误后确认，暂时失败的消息继续留在收件箱。Cloudflare KV 中的待处理内容是健康 JSON，保留上限为七天。
- **坚果云 WebDAV**。在坚果云创建目录，生成应用专用密码，把 HTTPS 目录地址、账号与专用密码保存到 PA。快捷指令用 PUT 将 JSON 上传为 `health-<日期>.json`，用 Base64 动作编码「账号:应用专用密码」，将 `Authorization` header 设为 `Basic <编码结果>`。默认保留网盘文件并记录本地游标。启用归档后，支持强 ETag 的文件可条件移动到同目录下 `processed/`，同名归档会覆盖。需要保留每次上传时，请使用含时间戳的独立文件名。
- **快捷指令**。参考 [iPhone 快捷指令教程](docs/shortcuts.md)设置请求地址、请求头和 JSON 请求体。首次在解锁状态手动运行并授予健康数据权限。个人自动化在手机上创建，可使用「闹钟停止时 → 立即运行」。
- **验证**。先点「测试拉取连接」检查远端认证和读取权限。手机发送一条数据后点「立即拉取同步」，查看最近同步和拉取来源状态。拉取器使用直连公网 HTTPS，宿主需要能直接访问远端。
