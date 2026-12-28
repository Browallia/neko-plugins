# neko-plugin-health-connect（安卓健康 & 小米运动健康 / Redmi Watch 6）

面向通用 Android Health Connect 生态并深度兼容小米运动健康与 Redmi Watch 6 的个人健康插件：

- **统一标准协议 `neko_simple_v1`**：支持每日步数、活动消耗、静息心率、HRV、血氧、四段睡眠分期与锻炼记录；
- **三条数据入口**：
  1. **Android Health Connect → 坚果云 WebDAV**（无需公网 IP）；
  2. **HTTPS Webhook 直连推送**（`/api/plugins/neko-plugin-health-connect/webhooks/ingest?format=simple`）；
  3. **小米隐私中心（`account.xiaomi.com`）导出导入**：流式解析 `hlth_center_fitness_data.csv`、`hlth_center_sport_record.csv` 或完整 `.zip` 归档，零临时解包；
- **本地分析与早报**：独立 SQLite、7 日睡眠四段堆叠柱状图（`stacked_bars`）、30 日基线 Z-score 恢复度评分、ACWR 训练负荷比与每日/每周健康简报。
