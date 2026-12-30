# 家庭主机远程连接配置指南

本插件需要 **Neko PA 1.6.0** 或更新版本，当前进程监督支持 **macOS 与 Linux** 宿主环境。宿主端口由宿主提供，Quick 与 Tailscale 的代理目标为该端口的 `127.0.0.1`。

## 1. 选择连接方式

| 模式 | 准备 | 适用场景 |
| --- | --- | --- |
| **Tailscale Serve（推荐）** | 同一 Tailnet 中登录主机和手机，在管理台开启 MagicDNS 和 HTTPS 证书，授权 Neko 所用系统账户运行 Serve | 固定私网地址；手机需保持 Tailscale 连接；切换 VPN 可能断连 |
| **Cloudflare Named** | 在 Cloudflare 后台创建远程托管隧道，设置主机名并将服务目标设为 Neko 的 `http://127.0.0.1:<宿主端口>`，将 Token 和 HTTPS 主机名填入插件 | 固定 HTTPS 地址，适合 PWA、推送跳转和快捷指令 |
| **Cloudflare Quick** | 安装 `cloudflared`，勾选临时域名确认项 | 免域名临时体验；重启会换入口，且服务商限制 SSE |

## 2. 安装依赖与安全前置条件

1. 将 `cloudflared` 或 `tailscale` 放进 **Neko 服务进程** 的 `PATH`：
   - **macOS**：`brew install cloudflared` 或 `brew install tailscale`
   - **Linux**：参考 [Cloudflare 软件包](https://pkg.cloudflare.com/) 与 [Tailscale 安装指南](https://tailscale.com/download/linux)
2. **设置强访问口令**：Cloudflare Named 与 Quick 要求宿主报告强 `AGENT_TOKEN`；Tailscale Serve 同样要求鉴权（弱口令会展示警告）。可用 `openssl rand -base64 32` 生成随机长口令并按宿主说明配置。
3. **手动确认启动**：安装并启用插件后，保存模式配置，依次点击「检测本机依赖」和「确认远程暴露风险并启动隧道」。`auto_start` 默认关闭，且仅支持显式开启的 Tailscale 私网模式；公网模式重载或修改连接配置后均需手动确认启动。

## 3. 远程自检与手机扫码

- **检查远程连接**：检查 CLI、宿主鉴权强度、本机 Web App Manifest、远程 HTTPS 和 Manifest、匿名访问是否返回 `401`，以及可观察到的 SSE 响应头。
- **Cloudflare Access**：若公网入口启用了 Cloudflare Access 登录拦截，匿名探活会单独提示已检测到 Access 访问控制，不会误判为隧道故障并触发反复重建；请检查 PWA 与快捷指令所需路径的访问策略。
- **SSE 验证**：插件诊断始终匿名，遇到 `401` 会提示在已登录的浏览器开发者工具 Network 中确认 `/api/events` 返回 `text/event-stream` 并及时收到 `sync` 事件。
- **手机使用**：连接在线后，插件面板提供可复制 HTTPS 地址与本地二维码；扫码后输入 Neko 访问口令。添加到主屏幕后，首次从桌面图标打开需再输入一次。

## 4. 探活、重试与高级配置

- **异常崩溃最大自动重连次数（`max_restart_attempts`）**：设为 `0` 表示无限指数退避重连（最长 60 秒）；设为 `1`~`20` 则限制重连次数。启用公网探活时，从首次确认 Neko 健康起，连续健康满 60 秒后重连计数归零。未满 60 秒时探活中断会重新计时；归零后再断线则按完整额度重连。
- **公网端到端探活（`e2e_probe_interval_sec` / `e2e_probe_fail_threshold`）**：默认每 30 秒检查 `<公网地址>/api/health`，并在系统休眠唤醒或出口网卡切换时立即复核。探活先看状态码，仅对 `200` 和 `503` 读取最多 4 KiB 的健康 JSON。遇到 `502`、`530` 等错误会复核本机健康；只有连续出现公网故障且每次本机正常才触发重建。
- **探活受限**：若响应声明的大小超过 256 KiB，或编码不受宿主支持，探活可能无法取得状态码。此时状态面板会提示原因，不会重建隧道。探活受限、访问拦截、本机异常和宿主排空都会中断连续故障计数。
- **IPv4 边缘锁定（`cloudflare_edge_ip_version`）**：需要配合静态直连路由绕开本机代理时，可设为 `4`（传递 `--edge-ip-version 4`）。
- **上线通知防抖（`online_debounce_sec`）**：隧道就绪并稳定指定秒数后再发布 `tunnel.online` 领域事件并同步可选固定网关。

## 5. 可选：免域名固定反代网关（Cloudflare Worker + Durable Object）

若使用 `cloudflare_quick` 并希望保持固定 PWA 入口，可参考 [`../examples/worker-gateway.js`](../examples/worker-gateway.js) 自建边缘反代网关：

1. 在 Cloudflare Worker 项目中按示例注释配置 `NEKO_GATE_DO` Durable Object 绑定（类名为 `NekoOriginGate`）并执行迁移；
2. 使用 `wrangler secret put NEKO_GATE_SECRET` 写入至少 32 位随机共享密钥；
3. 在插件设置「Cloudflare 配置 → 高级」中填入 `origin_gateway_url` 与 `origin_gateway_secret`。修改网关地址或轮换密钥时，运行中的 Quick 隧道会在当前会话内直接同步而无需重启隧道。

插件在发送前为每个网关原子保存递增序号 `seq`。只有收到匹配的回执，才会保存已确认的时间戳；本机时钟超前导致的失败不会让校时后的请求沿用错误时间。Worker 校验时间窗口和 `HMAC-SHA256(ts.seq.nonce.origin)` 后，Durable Object 在同一事务中检查顺序、消费防重放 Nonce 并更新上游。若已签名的更新落后，插件会根据 `409` 返回的最新顺序在重试额度内立即重试一次。

只有当网关回执确认本次上游地址和序号时，面板才把访问地址和二维码切换为固定入口。此后「检查远程连接」分别报告固定网关与临时隧道的结果；自动重连仍以临时隧道本身的探活为准。旧版 Worker 若不返回这些字段，请用随包示例更新。

移除网关或密钥、或更换配置后重试仍失败时，面板会使用当前临时地址；若入口有变化，插件也会通过 `tunnel.online` 通知订阅方。网关支持 HTTP、SSE 与 WebSocket（`101`）转发。只有与当前隧道同源的绝对地址和 `//域名/路径` 形式的重定向会改写到网关，保留路径、查询参数和片段；`/login` 等相对路径和其他域名保持不变。

> **安全提示**：停止使用后请及时停止隧道，并按需在服务商控制台撤销凭证与域名绑定。
