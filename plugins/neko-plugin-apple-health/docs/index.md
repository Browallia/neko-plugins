# 苹果健康同步：10 秒选对方式

在 Neko 插件中心启用「苹果健康与健身记录」后，只需选一种同步方式，1–3 分钟就能跑通：

| 你的情况 | 推荐方式 | 特点 |
| --- | --- | --- |
| 国内用户、不想折腾服务器（首选） | [坚果云 WebDAV](./webdav.md) | 注册坚果云即可用，免自建、免公网 |
| 有 Cloudflare 账号、想要阅后即焚中继 | [Reverse-Bark](./reverse-bark.md) | 手机发到 Worker，Neko 取完即删 |
| 已有公网 HTTPS 地址（如 Neko Tunnel） | [直连 Webhook](./webhook.md) | 手机直接推送到 Neko，无需中转 |

![三种同步方式从 iPhone 到 Neko 的数据流向](./assets/sync-modes-overview.webp)

按上面表格点进任意一篇完成配置，最后再按 [iPhone 快捷指令](./shortcuts.md) 在手机上配置自动发送即可。

- 同步方式选「双拉取」时，分别按坚果云和 Reverse-Bark 两篇填好配置即可。
- 自动拉取默认每 15 分钟一次，想改频率可在插件页「高级设置」里调整「自动拉取间隔（分钟）」。
