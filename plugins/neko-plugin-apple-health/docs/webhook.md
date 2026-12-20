# 高级版（直连推送）

适合 **Health Auto Export 高级版**（支持 App 内置后台定时自动化，月付 / 年付 / 买断以 App Store 实时标价为准）。只需 2 步即可直接推送到 Neko，无需写快捷指令、零中转。

![Health Auto Export 经 HTTPS 公网入口直连推送到 Neko](./assets/webhook-tunnel-flow.webp)

## 第 1 步：在 Neko 填公网地址并保存同步令牌

1. 在插件页将「同步方式」选为「高级版（直连推送）」，点「生成同步令牌」并复制。
2. 填好下表两项后点「保存配置」，保存后在顶部状态卡复制（或扫码获取）「HTTPS 同步地址」：

| Neko 配置项 | 填写内容 |
| --- | --- |
| HTTPS 公网源地址 | 你的公网域名根地址（如通过 Neko Tunnel 获得的 `https://neko.example.com`，末尾不带路径） |
| 同步令牌 | 刚才生成的独立同步令牌（不要填 Neko 登录密码） |

## 第 2 步：在 Health Auto Export 建 REST API 自动化

1. 打开 iPhone 上的 **Health Auto Export → 自动化（Automations）→ 新建 REST API**。
2. **URL** 粘贴第 1 步复制的同步地址（可直接在末尾追加 `?format=hae`）；**请求头（Headers）**新增 `Authorization`，值填 `Bearer <同步令牌>`（`Bearer` 后留一个空格）。
3. **导出格式**选 **JSON**、汇总粒度选**按天汇总**，勾选需要的健康指标与体能训练并开启自动同步。

点一次手动同步测试，回到 Neko 刷新看到「最近成功同步」时间更新即完成。若报 401 请核对 `Bearer` 空格与令牌是否一致；连不上则确认手机在 4G/5G 下能正常打开你的公网 HTTPS 地址。
