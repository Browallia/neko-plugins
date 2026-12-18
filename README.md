# Neko PA 插件

本仓库是可独立安装的插件 monorepo，联调宿主为 Neko PA 0.6.0。

| 插件 | 功能 |
| --- | --- |
| `neko-plugin-bark` | Bark iOS 推送、子任务及待办提醒 |
| `neko-plugin-tunnel` | 家庭主机远程 HTTPS 接入、连接状态和 iPhone 二维码 |

## 从 Neko PA 安装

打开「插件 → 安装外部插件」，使用以下任一来源。安装完成后，打开详情页，核对代码指纹和权限，点击启用。

- **本地目录**填写 `/home/tiger/neko-plugins`，并填写目标插件 ID。也可以直接填写 `/home/tiger/neko-plugins/plugins/neko-plugin-tunnel` 或 Bark 对应目录。
- **插件索引**填写 `/home/tiger/neko-plugins/registry.json`，在列表中选择插件。上架后，也可以填可公开读取的 HTTPS 索引地址，索引与 `dist/` 中的归档须一同发布。
- **GitHub**填写已发布的仓库地址，并填写目标插件 ID。

宿主会将软件包安装为独立副本。若已通过主仓库内置渠道安装 Bark，请先在隔离宿主中测试外部版本。宿主 0.6.0 的内置与外部安装渠道共用相同插件 ID。

## 目录与本地软链调试

每个插件放在 `plugins/<plugin-id>/`，目录名与 `plugin.json` 的 `id` 一致。入口、模块、说明和许可证放在各插件目录，跨插件共享的发布与测试工具放在顶层。

可把 checkout 软链到调试目录，再将解析后的绝对路径作为本地安装源。宿主 0.6.0 会拒绝作为安装源或位于软件包内的软链。

```bash
mkdir -p ~/neko-plugin-dev
ln -s /home/tiger/neko-plugins ~/neko-plugin-dev/checkout
realpath ~/neko-plugin-dev/checkout/plugins/neko-plugin-tunnel
```

修改源码后，在隔离宿主的插件详情页点「检查并更新」，核对新指纹后重新启用。宿主使用安装时的快照，普通重载只重读安装目录。

## 构建索引与测试

归档和索引跟随版本入库，便于本地即装即用。修改已发布插件时更新清单版本，并运行以下命令生成归档和 SHA-256。

```bash
python3 scripts/build_registry.py
PA_HOST=/home/tiger/personal-agent /home/tiger/personal-agent/.venv/bin/python -m pytest -q
```

测试使用临时数据库、安装目录、密钥和模拟 CLI。部署真实隧道的步骤见 [Tunnel 插件说明](plugins/neko-plugin-tunnel/README.md)。
