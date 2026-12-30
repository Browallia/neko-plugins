# 家庭主机远程连接（`neko-plugin-tunnel`）

> 用户安装、模式配置、探活调优与可选固定网关部署请查阅 **[用户配置指南 (`docs/index.md`)](docs/index.md)**。

## 兼容矩阵与运行要求

- **Manifest 契约**：`schema_version: "2.0"`
- **最低宿主版本**：`Neko PA >= 1.6.0`（因声明了 `events:publish:tunnel.online` 权限）
- **当前支持平台**：macOS / Linux（依赖宿主 POSIX FIFO 与 `ServiceSupervisor` 进程看门狗）

## 0.3.1

- 固定网关确认本次上游地址及更新序号后，远程入口和二维码才切换；未确认时继续使用临时地址。
- 同步仍按递增序号发送。系统校时后，先前被网关拒绝的时间戳不会阻碍重新绑定。
- 上线通知只在有订阅者接收后去重；暂时拒收时会有限次重试。
- 连接检查分别显示临时隧道和二维码所指固定网关的结果。自动重连仍检查隧道本身。

## 模块结构

- `plugin.py`：`TunnelPlugin` 生命周期、手动启动门禁、防抖事件发布（`tunnel.online`）、按固定网关持久化签名更新顺序与会话内有界重试
- `drivers/__init__.py`：`SupervisedDriver` 重连退避、连续确认健康 60 秒后重置重试预算、限量读取 `/api/health` JSON 的端到端探活（区分 `healthy` / `host_draining` / `access_protected` / `wrong_origin` / `probe_unreadable` / `local_fault` / `connector_failed`）
- `drivers/cloudflare.py`：Cloudflare Named / Quick 驱动，通过私有 FIFO 读取 `cloudflared` 日志并脱敏
- `drivers/tailscale.py`：Tailscale 前台 Serve 会话管理与关闭复核
- `health.py`：无凭证本机与远程诊断（Manifest、鉴权边界、SSE 缓冲检测）
- `examples/worker-gateway.js`：可选 Cloudflare Worker + Durable Object 强一致固定网关参考实现

## 权限与安全红线

- **高危权限**：声明 `process:spawn:cloudflared`、`process:spawn:tailscale`、`network:outbound:*`、`network:private`、`network:loopback`、`host:info`、`secrets:own`、`storage:own` 与 `events:publish:tunnel.online`。
- **公网禁止自启**：`auto_start` 默认关闭，且仅允许 Tailscale 私网模式生效；`cloudflare_named` / `cloudflare_quick` 在 `on_load` 或配置变更重载时始终拒绝自动启动，必须由用户在界面手动确认。
- **凭证隔离**：Cloudflare Tunnel Token 仅通过宿主密钥库与 `TUNNEL_TOKEN` 环境变量注入子进程，日志与诊断输出全程脱敏。

## 本地测试与维护

```bash
python3 scripts/build_registry.py --check
python3 scripts/build_catalog.py --check
python3 scripts/check_min_pa_version.py
pytest -q tests/test_tunnel.py tests/test_tunnel_resilience.py
npm run test:ui
```
