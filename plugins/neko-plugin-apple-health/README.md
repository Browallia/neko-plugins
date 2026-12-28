# 苹果健康与健身记录

将 iPhone 上的健康与体能训练记录同步到自托管 Neko PA 1.5.0+，或在宿主上导入 Apple Health 的历史归档。插件使用自己的 SQLite 数据库，提供六个只读 Agent 工具。

## 同步模式概览
> 从 0.7.3 升级：WebDAV 只允许坚果云官方域名。若宿主提示权限变化，请核对新权限与指纹并确认插件仍已启用。旧目录不受支持时会暂停拉取；请改为坚果云目录或切换直连推送。历史导入请重新选择绝对路径。

插件面向 **Health Auto Export** 提供两种同步方式，用户按所购版本在插件设置页二选一（完整用户向教程见 [docs/index.md](docs/index.md)）：

- **基础版（坚果云，`webdav`，默认）**：适合 Health Auto Export 基础版（一次性买断，国区约 ¥22，以 App Store 实时标价为准；支持手动导出与快捷指令动作，不支持 App 内置后台定时推送）。通过 2 步 iPhone 快捷指令把今日 JSON PUT 上传至坚果云 WebDAV，Neko 默认每 15 分钟自动拉取，无需公网地址。
- **高级版（直连推送，`webhook`）**：适合 Health Auto Export 高级版（订阅制或终身买断，支持 App 内置后台定时自动化）。在 App 内配置 REST API 自动化直接 POST 到 Neko 公网 HTTPS 入口，无需写快捷指令、零中转。

> 升级提示：从 0.3.0 的旧同步方式升级到 0.4.0 时，建议先在 0.3.0 插件页将「同步方式」切为「坚果云」或「直连 Webhook」并保存后再升级；运行时若检测到未识别的旧 `sync_mode` 值会安全回退为 `webdav`。

## 看板、简报与 Dreaming

- **内置 Skill（`bundled_skills`）**：随包提供 `skills/health-daily-coach.md`（日常恢复与训练指导）与 `skills/health-weekly-review.md`（周度/月度趋势复盘），启用后由宿主自动热加载，计算与推理分离并内置非医疗免责与缺数据降级协议。
- **双模式可视化看板（`views`）**：
  - `daily_dashboard`（`declarative`，默认开启主会话快捷入口与实时渲染）：展示恢复度、HRV 趋势及异常建议，并随 `health_get_summary` / `health_recovery_analysis` 的 `_ui_view` 自动呈现于主会话。早报和看板支持近 7 日的四段睡眠堆叠柱状图（`stacked_bars`），以 7.5h 为总睡眠参考线，点击可查看目标差值、入睡/醒来时间、睡眠效率和分期占比。未记录的分期不会推算；旧宿主或只有总时长时仍可查看原有趋势。
  - `sleep_chronobiology`（`sandbox_html`，默认按需点击渲染）：离线零外链的近 14–21 晚睡眠时间轴甘特图与 HRV/静息心率趋势交互看板，适配宿主明暗主题 CSS Token 并支持时间窗切换。
- **每日简报与每周复盘（`digest`）**：实现 `collect_digest`，支持 `daily`（昨日睡眠、步数、HRV/RHR 基线偏离、恢复度、锻炼与预警，一键下钻 `daily_dashboard`）与 `weekly`（本周均睡、睡眠债务、训练目标达成率、ACWR 负荷趋势与下周建议），支持历史日期回看与空数据优雅降级。

- **Dreaming 健康事实**：默认不参与。开启后提供最多 4 条 `personal` 事实：近七日睡眠债、HRV / 静息心率的基线偏离、训练负荷比。只读本地数据，不阻塞同步；事实不进入普通简报卡片。

## 安装与设置

1. 在 Neko PA 的「插件 → 安装外部插件」中选择仓库本地路径或 `registry.json`。选中 `neko-plugin-apple-health`，确认指纹及权限后启用。
2. 在插件页选择同步方式，打开「图文配置教程」，或直接阅读[教程概览](docs/index.md)。

### 高级版（直连推送 / Webhook）

1. 选中「高级版（直连推送）」，填写「远程访问地址」（如远程连接插件提供的访问地址）并点击「生成同步口令」。
2. 将新令牌保存到插件的「同步口令」字段并保存配置，顶部状态卡会展示完整的「HTTPS 同步地址」及二维码（仅含地址，不含令牌）。
3. 填写「所在时区」，例如 `Asia/Shanghai`。接收端将带偏移的时间戳转换至该时区后归日。请求顶层也可提供 `timezone`。
4. 手机端向以下路径发起 POST，请求头为 `Content-Type: application/json`，凭证用 `Authorization: Bearer <同步口令>` 或 `X-Plugin-Token: <同步口令>`：

   ```text
   /api/plugins/neko-plugin-apple-health/webhooks/ingest
   ```

### 基础版（坚果云 WebDAV 拉取）

1. 在坚果云创建目录（例如 `NekoHealth`）并生成第三方应用专用密码，在 Neko 插件页填写目录地址、坚果云邮箱与应用专用密码并保存。
2. 点击「测试拉取连接」确认远端认证与目录读取权限正常（测试通过会同步清除历史拉取错误和连续失败计数）。
3. 可直接点击[一键导入 iPhone 快捷指令](https://www.icloud.com/shortcuts/964ae16fddc2493496b65bbef2d4d562)，将顶部文本框改为 `坚果云邮箱:应用专用密码`（冒号前后不留空格），按需勾选两个 Health Auto Export 动作中的指标，绑定「睡眠专注模式」或「充电器断开」自动化即可覆盖更新 `1.json` 与 `workouts-1.json`（近 7 天全量健康与健身数据）。
4. 自动拉取默认每 15 分钟运行，设为 `0` 时仅手动点击「立即拉取同步」。默认保留云端文件并记录本地游标；开启归档后，支持强 ETag 的文件会条件移动到同目录下 `processed/`（同名归档会覆盖）。拉取器采用直连公网 HTTPS 与地址固定（防重绑定、禁用重定向）。

## 数据格式与 Health Auto Export 适配

1. **Health Auto Export（`hae`）**：支持 `{"data":{"metrics":[{"name":"step_count","units":"count","data":[{"qty":8420,"date":"2026-12-18 00:00:00 +0800"}]}],"workouts":[]}}` 结构，目标 URL 可追加 `?format=hae`。自动完成英里/公里、磅/千克、千焦/千卡、分钟/秒等单位换算，并内置常见中文与英文体能训练类型映射（如跑步、步行、骑行、游泳、力量训练、徒步、高强度间歇训练、瑜伽）。
2. **精简 JSON（`simple` / `neko_simple_v1`）**：兼容自定义快捷指令或其他客户端推送的结构化字典：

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

3. 省略 `format` 时会根据 `schema` 或 `data` 自动识别；显式值支持 `auto`、`simple`、`hae`（`neko_v1` 为 `simple` 别名）。单请求上限 2 MiB，每分钟最多 60 次。24 小时内完整重传返回 `duplicate: true`；格式或业务校验错误返回 JSON `ok: false`；数据库写入繁忙时返回 `retryable: true`，可稍后重发原请求。

## 与 Tunnel 一起使用

启用 `neko-plugin-tunnel` 后，将其固定 HTTPS 源地址填入本插件的「远程访问地址」。Cloudflare Named Tunnel 若启用了 Access，可为本插件 Webhook 路径单独配置放行并继续使用插件令牌鉴权；Tailscale Serve 需要手机加入同一 tailnet；Quick Tunnel 临时域名变更后需更新手机端 URL。

## 历史导入与健身目标

1. 在 iPhone「健康 → 头像 → 导出所有健康数据」导出，将文件复制到 Neko PA 所在主机，填写该机绝对路径并点击「导入本地 XML/ZIP」。
2. 插件流式解析 UTF-8 XML，使用磁盘临时库聚合，解析成功后分批提交；写入中断时已提交分片会保留，可重跑完成剩余写入。ZIP 仅读取其中唯一的 `export.xml`，校验所有成员路径且不解压到宿主路径，申报总大小及读取 XML 均限 2 GiB。
3. 睡眠摘要按本地醒来日归日，分期合并同类重叠区间，总睡眠取睡眠区间并集。训练记录按归一化类型、起始分钟和时长分钟去重，有原生 UUID 时也参与匹配。
4. 在设置中选择目标类型、目标值与启用状态后点击「应用健身目标」，由 `health_manage_goals` 查询。

## 本地联调

将 `NEKO_AGENT_URL` 设为已启用插件的本机实例回环地址，使用一次性测试令牌和模拟数据：

```bash
read -rs -p '同步口令 ' health_token
curl -fsS "${NEKO_AGENT_URL:?请设置本机回环地址}/api/plugins/neko-plugin-apple-health/webhooks/ingest?format=simple" \
  -H "Authorization: Bearer ${health_token}" \
  -H 'Content-Type: application/json' \
  --data '{"date":"2026-12-18","timezone":"Asia/Shanghai","metrics":{"steps":8420}}'
unset health_token
```

在 Neko 中查询 `health_get_summary`，设置 `start_date` 与 `end_date` 均为 `2026-12-18`，期望当日步数为 `8420`。

## Agent 工具

| 工具 | 返回信息 |
| --- | --- |
| `health_get_summary` | 最多 90 天的每日指标、总量、日均值及区间前 30 天基线（附带 `_ui_view` 指向 `daily_dashboard`） |
| `health_list_workouts` | 近期训练明细，可按日期与类型筛选 |
| `health_training_trends` | 按周或月统计训练次数、距离、时长、消耗、TRIMP 与 7d/28d EWMA ACWR 训练负荷（不足 21 天降级 7 日时长），周视图含目标进度 |
| `health_recovery_analysis` | 睡眠分期、30 日基线 Z-score（lnHRV/RHR/呼吸率）、4 因子可解释恢复度、7 日睡眠债务与入睡波动、TRIMP/ACWR 与 3 信号早期异常预警（附带 `_ui_view` 指向 `daily_dashboard`） |
| `health_manage_goals` | 健身目标、数值和启用状态 |
| `health_sync_status` | 上次同步、各来源统计、历史覆盖和本次导入状态 |

数据库位于宿主分配的插件数据目录下的 `apple_health.db`，令牌与专用密码由宿主独立凭证存储管理。

网络边界：本发行包只允许向 `dav.jianguoyun.com` 的指定 HTTPS 目录拉取或归档，不跟随重定向。直连推送仅将管理员设置的 HTTPS 域名（443）拼接固定接收路径展示为二维码，不向该域名发起请求。历史导入仅接受设置中的绝对 XML/ZIP 文件路径，所有目录及文件均禁止符号链接；审计只记录是否配置，不记录路径或内容。
