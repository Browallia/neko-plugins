# 安卓健康同步配置指南

**安卓健康同步（Android Health Sync）** 将睡眠分期、心率、血氧、步数和训练记录整理到本地，供你查看恢复度评分、训练负荷（ACWR）及每日和每周简报。健康指标仅供日常参考，不能替代医疗诊断。

在 Neko 中启用「安卓健康同步」后，日常同步选一种方式即可：
不想开放 Neko 的入站地址，选 **WebDAV**；手机能安全访问 Neko 的 HTTPS 地址，选 **直连推送**。

## 兼容数据源

- **安卓健康应用和可穿戴设备**：插件不会直接读取手机、手表或手环。请先将设备记录同步到配套应用，再用导出应用或自动化任务生成 `neko_simple_v1` 每日汇总。
- **Health Connect**：在安卓系统中授予导出应用所需的读取权限，导出包含 `records` 数组的 JSON。实际可用的指标取决于写入的数据和授权范围。
- **小米运动健康（Xiaomi Health）**：可通过小米隐私中心下载 CSV 或 ZIP，在运行 Neko 的电脑上[导入历史记录](#导入历史记录)，无需配置日常同步。

## 准备手机数据

1. 将导出的记录保存为 UTF-8 JSON。以下为两种可直接测试的格式，任选一种保存为 `today.json`。
2. 在插件高级设置中确认时区，默认为 `Asia/Shanghai`。时间建议带偏移量；没有偏移量的时间按该时区解释。系统缺少时区数据或时区名无效时使用 UTC。可直接填写 `UTC`、`Z`、`+08:00`、`-05:00`、`UTC+8` 或 `GMT+08:00`，无需安装时区包。

### 每日汇总：neko_simple_v1

`date` 是当地日期。步数和活动热量是当天总量，睡眠时长以小时计，训练时长以分钟计。多日可用 `days` 数组包裹多个这样的对象。

同一来源只跳过与上次成功导入内容完全相同的快照。比如步数从 100 改为 200 后，再上传原来的 100 也能恢复。Webhook、各 WebDAV 文件和各本机导入路径分别比较。

```json
{
  "schema": "neko_simple_v1",
  "date": "2026-12-18",
  "metrics": {"steps": 8420, "active_energy_kcal": 465.2, "resting_heart_rate": 56},
  "sleep": {
    "start_at": "2026-12-17T23:30:00+08:00",
    "end_at": "2026-12-18T07:00:00+08:00",
    "deep_hours": 1.5, "core_hours": 4.0, "rem_hours": 1.75, "awake_hours": 0.25
  },
  "workouts": [
    {"workout_type": "running", "start_at": "2026-12-18T08:00:00+08:00", "duration_min": 30}
  ]
}
```

### 逐条上传：Health Connect JSON

步数和千卡按区间累加，睡眠按醒来日合并。更正时保留原记录的 `metadata.id`、`id` 或 `recordId`，并更新 `metadata.lastModifiedTime` 或 `updatedAt`。没有 ID 时，更改时间区间可能被识别为新记录。

- 同一区间、睡眠片段或训练的新旧记录都有修订时间时，忽略严格更早的修订；相等或任一缺失时，以后导入的记录为准。无修订时间的更正保留已有修订时间，防止旧版本随后覆盖。
- 静息心率、平均心率、心率变异性、血氧和体重按日期和指标分别比较采样时间，不让早上的读数覆盖当天较晚的读数。采样时间相同时再比较修订时间。每日汇总可用 `time` 或 `timestamp` 提供采样时间；没有采样时间时使用修订时间，两者都没有时按导入顺序更新。

```json
{
  "records": [
    {
      "recordType": "StepsRecord",
      "metadata": {"id": "walk-1812", "lastModifiedTime": "2026-12-18T09:10:00+08:00"},
      "startTime": "2026-12-18T08:00:00+08:00",
      "endTime": "2026-12-18T09:00:00+08:00",
      "count": 3500
    },
    {
      "recordType": "ActiveCaloriesBurnedRecord",
      "startTime": "2026-12-18T08:00:00+08:00",
      "endTime": "2026-12-18T09:00:00+08:00",
      "energy": {"inKilocalories": 168.5}
    },
    {
      "recordType": "SleepSessionRecord",
      "id": "sleep-1812",
      "startTime": "2026-12-18T00:00:00+08:00",
      "endTime": "2026-12-18T07:00:00+08:00"
    }
  ]
}
```

不要用多种格式重复导入同一段活动或睡眠。第一次测试后，可问 Neko「查询 2026-12-18 的健康汇总」，核对步数和睡眠。查询或查看看板时，请使用真实存在的日历日期（`YYYY-MM-DD`）。

## 方式一：从 WebDAV 拉取

1. 在坚果云新建 `NekoHealth` 目录，在账户信息的安全选项中为第三方应用生成应用专用密码，不用主账号密码。
2. 在插件选择「坚果云或其他 WebDAV」，填写 `https://dav.jianguoyun.com/dav/NekoHealth/`、账号邮箱和应用专用密码，保存。
3. 其他服务请填该服务的公网 HTTPS 目录、用户名和应用密码。目录须支持 Basic 鉴权、`PROPFIND` 列出文件及 `GET` 下载，不是分享网页。
4. 在手机上用 WebDAV 客户端或自动化任务将 `today.json` 上传到这个目录。请把 `.json` 文件直接放在目录内，每个不超过 4 MiB。
5. 点击「立即拉取 WebDAV 同步」。默认每 30 分钟拉取一次；在高级设置把间隔改为 `0` 即仅手动拉取。

**为什么申请 `network:outbound:*`？** 通用 WebDAV 的域名由你填写，无法提前列出全部域名。此权限允许向任意公网 HTTPS 主机发起受管请求，插件只向配置的目录及其同源文件发送 WebDAV 凭证。请核实域名和证书，勿使用不可信的服务或公开分享健康文件。插件未申请私网或回环访问权限。

每批最多处理 40 个文件。批次时间用完时，未下载完的文件计入「剩余」，不计入「拒绝」，可立即再次拉取。先处理新增或变更的文件，再重试退避到期的失败文件。没有 ETag 和最后修改时间的普通文件至少间隔 5 分钟才重新读取，优先检查最久未读的文件。目录列表须为不含 DTD 或实体声明的 UTF-8 XML，最大 1 MiB。

## 方式二：HTTPS Webhook 直连推送

1. 准备手机可访问、证书有效的 Neko HTTPS 入口。若通过反向代理对外提供服务，只开放下面的 `POST` 路径，并保留 `Authorization` 请求头。
2. 在插件选择「HTTPS 直连推送」，点击「生成同步口令」，将生成值填回「Webhook 同步口令」并保存。不要使用宿主登录令牌。
3. 在 Tasker 的「HTTP 请求」中选 `POST`，网址填 HTTPS 入口加 `/api/plugins/neko-plugin-android-health/webhooks/ingest`。正文填上述 JSON 或保存其完整内容的变量。
4. 添加以下两行请求头。`%NEKO_TOKEN` 代表手机端保存的同步口令变量。不要将口令放入网址、共享任务或日志。

```text
Authorization: Bearer %NEKO_TOKEN
Content-Type: application/json
```

也可用手机终端的 `curl` 测试。将 `NEKO_HTTPS_ORIGIN` 设为不带末尾斜杠的 HTTPS 入口，将 `NEKO_INGEST_TOKEN` 设为同步口令，在 `today.json` 所在目录执行：

```sh
curl -sS -i -H "Authorization: Bearer ${NEKO_INGEST_TOKEN}" \
  -H "Content-Type: application/json" --data-binary @today.json \
  "${NEKO_HTTPS_ORIGIN}/api/plugins/neko-plugin-android-health/webhooks/ingest"
```

- HTTP `200` 且 `ok: true` 才表示接收成功；`duplicate: 1` 表示内容已入库。
- HTTP `200` 且 `ok: false`、`status: "invalid_input"` 时，请按 `error` 修正 JSON，不要原样重试。
- HTTP `401` 请核对口令；`413` 请分批发送，每次最多 2 MiB；`429` 请降低频率，每分钟最多 60 次。

## 导入历史记录

1. 登录[小米账号](https://account.xiaomi.com/)，在隐私中心申请下载小米运动健康数据。收到归档后，先保存到运行 Neko 的电脑。
2. 打开插件高级设置中的「兼容数据源导入」。在「小米运动健康导出文件路径」填写完整 ZIP 或单个 `hlth_center_fitness_data.csv`、`hlth_center_sport_record.csv` 文件的绝对路径。
3. 保存后点击「导入小米运动健康 CSV / ZIP」。插件可直接读取未加密的 ZIP；若 ZIP 加密，请先在本机解压，再分别导入对应 CSV。单个 CSV 不超过 128 MiB 和 500,000 行数据，归档内所读 CSV 合计不超过 256 MiB。超限时整次导入失败，不保存部分记录。
4. 核对状态卡中的日期范围和记录数。若提示 ZIP 损坏或 CSV 格式异常，请重新下载完整归档；若提示 CSV 数值无效，请核对对应记录的数值后再导入。导出文件可能包含个人信息，请保管好原件，不要上传到公共目录。

文件按实际内容而非修改时间去重。有每日步数时优先采用每日总量；否则按日期、时间、记录类型和步数去除重复分段后求和。
