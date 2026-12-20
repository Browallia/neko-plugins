# iPhone 快捷指令

在 iPhone 打开「快捷指令」，点右上角「+」新建一个快捷指令，例如命名为「同步健康到 Neko」。

## 1. 先准备一条步数记录

1. 添加「当前日期」和「格式化日期」，选择自定格式 `yyyy-MM-dd`。
2. 添加「查找健康样本」，选「步数」与「今天」。有多个设备时先选一个来源，避免把重叠记录重复相加。
3. 添加「计算统计数据」，选择「总和」。
4. 添加「字典」，建立 `schema`（文本）、`date`（格式化日期）和 `metrics`（嵌套字典），其中 `steps` 填总和。你的字典应类似下面的示例。

```json
{
  "schema": "neko_simple_v1",
  "date": "2026-01-01",
  "metrics": { "steps": 123 }
}
```

![步骤积木与三种发送方式](./assets/shortcut-blocks-diagram.webp)

## 2. 发送到你选的同步服务

添加「获取 URL 内容」。展开动作的详细设置，把请求体设为 JSON，加入刚才的 `schema`、`date` 和 `metrics`。请求头 `Content-Type` 填 `application/json`。

| 方案 | 方法与地址 | Authorization 请求头 |
| --- | --- | --- |
| [坚果云](./webdav.md) | PUT，在目录地址末尾加 `health-日期.json`，将日期替换为格式化日期变量 | `Basic` 加空格，再拼接 Base64 编码后的「邮箱:应用专用密码」 |
| [Reverse-Bark](./reverse-bark.md) | POST，Worker 地址末尾加 `/push` | `Bearer` 加空格，再拼接 `PUSH_TOKEN` |
| [直连 Webhook](./webhook.md) | POST，复制 Neko 插件诊断详情中的完整 HTTPS 同步地址 | `Bearer` 加空格，再拼接「同步令牌」 |

坚果云可用快捷指令里的「Base64 编码」动作处理「邮箱:应用专用密码」。同一天再次上传会更新当天的文件。快捷指令中保存的密码或令牌会随快捷指令内容一起共享，分享前请清除凭证。

## 3. 在解锁状态手动运行

第一次需要允许快捷指令读取「步数」。运行成功后，坚果云和 Reverse-Bark 用户回 Neko 点「立即拉取同步」，直连用户直接看最近成功同步时间。如果没有步数，先到「健康」确认今天有记录，再检查快捷指令的读取权限。

![首次运行时授权所需健康数据](./assets/ios-shortcut-health-permission.webp)

## 4. 设置每天自动运行

在「快捷指令 → 自动化」点「+」，选择「闹钟 → 当停止时 → 立即运行」，再选刚建好的快捷指令。也可以选择「特定时间」作为触发条件。设置后用一次实际触发验证健康数据是否能在你的 iOS 设备上正常读取。

![闹钟停止时立即运行快捷指令](./assets/ios-automation-alarm-trigger.webp)
