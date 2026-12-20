# iPhone 快捷指令（3 步自动上报）

在 iPhone 打开系统自带的「快捷指令」App，点右上角「+」新建一个快捷指令（例如命名为「同步健康到 Neko」）。

## 第 1 步：读取步数并拼好数据

依次添加 4 个动作：「当前日期」→「格式化日期」（自定格式填 `yyyy-MM-dd`）→「查找健康样本」（选「步数」与「今天」，多设备建议指定单个来源）→「计算统计数据」（选「总和」）。
再加一个「字典」动作，放入 `schema`（文本填 `neko_simple_v1`）、`date`（选格式化日期）和 `metrics`（嵌套字典，里面新建数字 `steps` 选刚才的总和）。

![快捷指令核心积木与三种发送方式](./assets/shortcut-blocks-diagram.webp)

## 第 2 步：按所选方式发给 Neko

添加「获取 URL 内容」，展开选项：请求体选「JSON」并把上面 3 个字段放进去，请求头加一条 `Content-Type` 填 `application/json`，再按你选的方案填好 URL、方法和 `Authorization` 请求头：

| 同步方式 | 方法与 URL | Authorization 请求头 |
| --- | --- | --- |
| [坚果云 WebDAV](./webdav.md) | `PUT`：`目录地址` + `health-` + 格式化日期 + `.json` | `Basic ` + 对「邮箱:应用专用密码」执行快捷指令的「Base64 编码」动作得到的结果 |
| [Reverse-Bark](./reverse-bark.md) | `POST`：`Worker 地址` + `/push` | `Bearer ` + `PUSH_TOKEN` |
| [直连 Webhook](./webhook.md) | `POST`：插件页状态卡里的「HTTPS 同步地址」 | `Bearer ` + `同步令牌` |

提示：快捷指令里保存的密码或令牌会随共享链接一起发出，如需分享给他人请先删掉凭证。

## 第 3 步：手动跑通并设每日自动运行

保持 iPhone 解锁，点右下角运行一次并在弹窗里「允许」读取步数；回到 Neko 点「立即拉取同步」（直连模式直接看状态），确认最近同步时间更新。
最后进入「快捷指令 → 自动化 → +」，选「闹钟 → 当停止时 → 立即运行」并绑定这个快捷指令，之后每天关掉闹钟就会自动同步。
