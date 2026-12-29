# 家庭主机远程连接

需要 Neko PA 1.5.0 或更新版本。宿主端口由宿主提供，Quick 与 Tailscale 的代理目标为该端口的 `127.0.0.1`。安装并启用插件后，保存模式配置，点击「检测本机依赖」和「启动隧道」。默认由用户手动启停。

| 模式 | 准备 | 适用场景 |
| --- | --- | --- |
| Tailscale Serve | 同一 Tailnet 中登录主机和手机，在管理台开启 MagicDNS 和 HTTPS 证书，授权 Neko 所用系统账户运行 Serve | 固定私网地址；手机需保持 Tailscale 连接；切换 VPN 可能断连 |
| Cloudflare Named | 在 Cloudflare 后台创建远程托管隧道，设置主机名，并将服务目标设为 Neko 的 `http://127.0.0.1:<宿主端口>`。将 Token 和 HTTPS 主机名填入插件 | 固定 HTTPS 地址，适合 PWA、Bark 跳转和快捷指令 |
| Cloudflare Quick | 安装 cloudflared，勾选临时域名确认项 | 免域名临时体验；重启会换入口，且服务商限制 SSE |

Cloudflare Named 与 Quick 要求宿主报告强 `AGENT_TOKEN`。Tailscale Serve 同样要求鉴权，弱令牌会显示警告。可用 `openssl rand -base64 32` 生成新令牌，再按宿主说明配置。Cloudflare Tunnel Token 由宿主独立存储，通过 `TUNNEL_TOKEN` 注入 cloudflared 子进程。

将 `cloudflared` 或 `tailscale` 放进 **Neko 服务进程** 的 PATH。在 macOS 可以通过 Homebrew 安装；Linux 可使用 [Cloudflare 软件包](https://pkg.cloudflare.com/) 和 [Tailscale 安装指南](https://tailscale.com/download/linux)。Tailscale 使用前台 Serve 会话，关闭时由 tailscaled 清理并复核会话；有 Serve 或 Funnel 占用目标端口时，应选择另一个端口。Named 模式的路由由 Cloudflare 后台管理，启动后用插件自检确认公网主机名确实指向 Neko。

「检查远程连接」检查 CLI、宿主鉴权强度、本机 Web App Manifest、远程 HTTPS 和 Manifest、匿名访问是否得到 401，以及可观察到的 SSE 响应头。若 Cloudflare Access 返回登录跳转，请检查 PWA 和快捷指令所访问的路径及访问策略。SSE 首帧需要登录后的浏览器验证。可在同一远程地址的已登录浏览器中打开开发者工具 Network，观察 `/api/events` 返回 `text/event-stream` 并及时收到 `sync` 事件。插件的诊断请求始终匿名，遇到 401 会提示需要浏览器验证。

连接在线后，插件面板显示可复制的 HTTPS 地址和本地渲染的二维码。扫码后输入 Neko 的访问口令。添加到 iPhone 主屏幕后，首次从图标打开时需再输入一次。

**高危权限：启动外部进程并开放远程访问。** 安装或升级时请核对进程授权；启动前确认口令强度、域名与访问策略。`auto_start` 默认关闭，仅支持显式开启的 Tailscale 私网；公网模式即使旧配置为真，重载或更改连接配置后也需要手动确认启动。停止后请按需在服务商处撤销凭证和域名绑定。
