# 选一种同步方式

只需要选一种。先在 Neko 插件中心启用「苹果健康与健身记录」，再回到这里看对应步骤。

| 你的情况 | 选这个 |
| --- | --- |
| 想最快开始，没有公网地址，也不想部署服务 | [坚果云](./webdav.md) |
| Neko 在家里，只能主动连外网，愿意部署 Cloudflare Worker | [Reverse-Bark](./reverse-bark.md) |
| 已有手机能访问的 HTTPS 地址，例如通过 Neko Tunnel | [直连 Webhook](./webhook.md) |

![三种同步方式从 iPhone 到 Neko 的数据流向](./assets/sync-modes-overview.webp)

完成同步服务的配置后，按 [iPhone 快捷指令](./shortcuts.md) 手动发送一次。开启双拉取时，按坚果云和 Reverse-Bark 两篇分别完成配置。拉取间隔默认为 15 分钟，可在「高级设置」里调整。
