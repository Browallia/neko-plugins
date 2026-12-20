# 直连 Webhook

已配置 Neko Tunnel 或自建反向代理时，iPhone 可以直接把健康数据发到 Neko。先在手机上确认该 HTTPS 地址可访问，再继续。

![iPhone 经 HTTPS 公网入口把数据发送到 Neko](./assets/webhook-tunnel-flow.webp)

## 1. 在 Neko 填两项

先选「直连 Webhook」，保存方案后点「生成同步令牌」。将生成的令牌复制到「同步令牌」，在「HTTPS 公网源地址」填形如 `https://neko.example.com` 的地址，然后再次保存。请使用独立的同步令牌，宿主访问令牌用于登录 Neko。

## 2. 在 iPhone 配置推送

在 [iPhone 快捷指令](./shortcuts.md) 中选择直连 Webhook 对应的 URL 和请求头。你也可以展开「诊断详情」，在「HTTPS 同步地址」处复制完整地址。

```text
https://neko.example.com/api/plugins/neko-plugin-apple-health/webhooks/ingest
```

## 3. 发送一次验证

解锁 iPhone 手动运行快捷指令，回到 Neko 查看最近成功同步时间。遇到 401 时，检查请求头 `Authorization` 中 `Bearer` 后是否有一个空格，以及所用令牌是否和插件页保存的一致。如果手机在外网时连不上，先检查 Tunnel 或反向代理地址。
