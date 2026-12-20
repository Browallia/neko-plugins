# Reverse-Bark 收件箱

在 Cloudflare 后台新建 KV 命名空间和 Worker，将 `worker.js` 粘贴到 Worker 编辑器。添加名为 `HEALTH_INBOX` 的 KV 绑定以及两个不同的 Secret `PUSH_TOKEN` 和 `PULL_TOKEN`，再部署代码。可以在苹果健康插件中生成一对令牌。

也可以在本目录使用 Wrangler。先运行 `npx wrangler kv namespace create HEALTH_INBOX`，将返回的 ID 写入 `wrangler.toml`，然后依次运行：

```sh
npx wrangler secret put PUSH_TOKEN
npx wrangler secret put PULL_TOKEN
npx wrangler deploy
```

将 Worker 的 HTTPS 源地址和 `PULL_TOKEN` 保存到 PA。手机使用 `POST /push`，请求头为 `Authorization: Bearer <PUSH_TOKEN>`，请求体为健康 JSON，单条上限 2 MiB。PA 用 `PULL_TOKEN` 调用 `GET /health`、`GET /pull` 和 `POST /ack`。数据在 KV 中以 JSON 暂存，未确认数据七天后过期。KV 的最终一致性可能造成可见性延迟或重复投递，PA 会按消息 ID 去重并重发确认。
