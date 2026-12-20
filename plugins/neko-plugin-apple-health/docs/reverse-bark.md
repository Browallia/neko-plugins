# Reverse-Bark（阅后即焚中继）

iPhone 把健康数据发给你的 Cloudflare Worker，Neko 取走入库后自动删除云端暂存（最多保留 7 天），Neko 无需公网入口。

## 第 1 步：在 Neko 生成一对令牌

在插件页把「同步方式」选为「Reverse-Bark」并保存，再点「生成一对读写令牌」。
把生成的 `PUSH_TOKEN`（给 iPhone 发送用）和 `PULL_TOKEN`（给 Neko 拉取用）分别存好，不要填混。

![手机与 Neko 使用不同令牌访问 Worker 收件箱](./assets/reverse-bark-token-flow.webp)

## 第 2 步：部署 Cloudflare Worker

登录 [Cloudflare 控制台](https://dash.cloudflare.com/)，新建一个 KV 命名空间，再新建一个 Worker；完整 Worker 代码与部署模板见插件包 `templates/reverse-bark-worker/`（将 `worker.js` 贴入编辑器部署即可）。
在 Worker 设置里绑定该 KV（变量名必须填 `HEALTH_INBOX`），再添加两个 Secret：`PUSH_TOKEN` 和 `PULL_TOKEN`，分别填入第 1 步生成的两个令牌，部署后复制 Worker 的 HTTPS 地址。

## 第 3 步：回到 Neko 填两项并验证

把下表两项填入 Neko 插件页并点「保存配置」，然后点「测试拉取连接」确认通过：

| Neko 配置项 | 填写内容 |
| --- | --- |
| Worker 地址 | 刚部署好的 Worker HTTPS 地址（如 `https://neko-health-relay.your-name.workers.dev`） |
| 拉取令牌（PULL_TOKEN） | 第 1 步生成的 `PULL_TOKEN` |

按 [iPhone 快捷指令](./shortcuts.md) 用 `PUSH_TOKEN` 手动发一条数据，回 Neko 点「立即拉取同步」，看到最近成功同步时间更新即可（遇到 401 请核对 Neko 填的是 `PULL_TOKEN`、手机填的是 `PUSH_TOKEN`）。

![保存配置、测试拉取连接和立即拉取同步](./assets/neko-sync-verify-card.webp)
