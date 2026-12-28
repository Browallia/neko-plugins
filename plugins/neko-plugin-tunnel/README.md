# 家庭主机远程连接

需要 Neko PA 1.3.0 或更新版本。宿主端口由宿主提供，Quick 与 Tailscale 的代理目标为该端口的 `127.0.0.1`。安装并启用插件后，保存模式配置，点击「检测本机依赖」和「启动隧道」。默认由用户手动启停。

| 模式 | 准备 | 适用场景 |
| --- | --- | --- |
| Tailscale Serve | 同一 Tailnet 中登录主机和手机，在管理台开启 MagicDNS 和 HTTPS 证书，授权 Neko 所用系统账户运行 Serve | 固定私网地址；手机需保持 Tailscale 连接；切换 VPN 可能断连 |
| Cloudflare Named | 在 Cloudflare 后台创建远程托管隧道，设置主机名，并将服务目标设为 Neko 的 `http://127.0.0.1:<宿主端口>`。将 Token 和 HTTPS 主机名填入插件 | 固定 HTTPS 地址，适合 PWA、Bark 跳转和快捷指令 |
| Cloudflare Quick | 安装 cloudflared，勾选临时域名确认项 | 免域名临时体验；重启会换入口，且服务商限制 SSE |

Cloudflare Named 与 Quick 要求宿主报告强 `AGENT_TOKEN`。Tailscale Serve 同样要求鉴权，弱令牌会显示警告。可用 `openssl rand -base64 32` 生成新令牌，再按宿主说明配置。Cloudflare Tunnel Token 由宿主独立存储，通过 `TUNNEL_TOKEN` 注入 cloudflared 子进程。

将 `cloudflared` 或 `tailscale` 放进 **Neko 服务进程** 的 PATH。在 macOS 可以通过 Homebrew 安装；Linux 可使用 [Cloudflare 软件包](https://pkg.cloudflare.com/) 和 [Tailscale 安装指南](https://tailscale.com/download/linux)。Tailscale 使用前台 Serve 会话，关闭时由 tailscaled 清理并复核会话；有 Serve 或 Funnel 占用目标端口时，应选择另一个端口。Named 模式的路由由 Cloudflare 后台管理，启动后用插件自检确认公网主机名确实指向 Neko。

「检查远程连接」检查 CLI、宿主鉴权强度、本机 Web App Manifest、远程 HTTPS 和 Manifest、匿名访问是否得到 401，以及可观察到的 SSE 响应头。若 Cloudflare Access 返回登录跳转，请检查 PWA 和快捷指令所访问的路径及访问策略。SSE 首帧需要登录后的浏览器验证。可在同一远程地址的已登录浏览器中打开开发者工具 Network，观察 `/api/events` 返回 `text/event-stream` 并及时收到 `sync` 事件。插件的诊断请求始终匿名，遇到 401 会提示需要浏览器验证。

连接在线后，插件面板显示可复制的 HTTPS 地址和本地渲染的二维码。扫码后输入 Neko 的访问口令。添加到 iPhone 主屏幕后，首次从图标打开时需再输入一次。

## 高可用自愈、代理旁路与 PWA 稳定入口（v0.3.0+）

- **无限封顶退避自愈**：将「异常崩溃最大自动重连次数」设为 `0`（默认）后，隧道断连将以 `2s → 4s → 8s → 16s → 32s → 60s` 封顶无限重试，不再永久停在 `degraded`。
- **公网端到端探活 + 休眠/切网快速触发**：默认每 30 秒匿名检查 `<公网地址>/api/health`，并在检测到系统休眠唤醒（墙钟与单调时钟跳变）或出口网卡变化时立即核验；连续失败达到阈值（默认 2 次）自动强杀假死进程并重建。
- **防抖稳定通知**：默认等待 5 秒确认链路未闪断后再同步固定网关并发出 `tunnel.online` 事件，避免网络抖动触发通知风暴。
- **绕开本机代理 / TUN（如 FlClash / Clash Verge）**：建议开启「传输方式 = 兼容模式（HTTP/2）」与「边缘节点协议栈 = 仅 IPv4」，并配合宿主仓库 `scripts/windows/setup-vpn-bypass.ps1` 将 Cloudflare Edge 网段（`198.41.192.0/24`、`198.41.200.0/24`）直指物理网卡默认网关。
- **零域名稳定入口方案（可选）**：若暂不购买域名，可将 [`docs/worker-gateway.js`](docs/worker-gateway.js) 部署到 Cloudflare Workers（绑定 KV `NEKO_GATE_KV` 与密钥 `GATE_SECRET`），并在插件高级设置中填入固定反代网关地址与签名密钥；每次 Quick Tunnel 重建后会自动通过 HMAC-SHA256 `PUT /_gate/origin` 原子更新上游，手机 PWA 无需重装。

