# 坚果云

iPhone 先把当天的数据存到坚果云，Neko 再从坚果云取回。准备一个坚果云账号即可开始。

## 1. 创建目录并拿到应用密码

1. 登录 [坚果云](https://www.jianguoyun.com/)，在「我的文件」新建同步文件夹 `NekoHealth`。
2. 打开「账户信息 → 安全选项 → 第三方应用管理」，添加应用，名称可填 `Neko`。
3. 复制生成的应用专用密码，保存在密码管理器里。

![在坚果云创建 NekoHealth 目录](./assets/jianguoyun-create-folder.webp)

![找到 WebDAV 地址、邮箱与应用专用密码](./assets/jianguoyun-app-password.webp)

## 2. 在 Neko 填三项

在插件页选「坚果云」。

| 插件字段 | 填写内容 |
| --- | --- |
| 目录地址 | `https://dav.jianguoyun.com/dav/NekoHealth/`，末尾换成你创建的文件夹名 |
| 坚果云邮箱 | 登录坚果云用的邮箱 |
| 应用专用密码 | 刚生成的第三方应用密码 |

![坚果云账号信息和 Neko 三个字段的对应关系](./assets/webdav-form-mapping.webp)

## 3. 试一次同步

点「保存配置 → 测试拉取连接」。如果提示登录失败，检查邮箱与应用密码。若提示目录不存在，核对文件夹名称与目录地址。

按 [iPhone 快捷指令](./shortcuts.md) 中的坚果云一行设置上传，在手机上手动运行一次，再回 Neko 点「立即拉取同步」，查看最近成功同步时间。Neko 默认保留坚果云中的文件。

![保存、测试连接和立即拉取同步](./assets/neko-sync-verify-card.webp)
