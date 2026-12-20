"""Build the plugin's status-panel setup guide from non-secret configuration."""

import json
import shlex
from pathlib import Path

TEMPLATE = Path(__file__).parent / "templates" / "reverse-bark-worker"
WORKER = (TEMPLATE / "worker.js").read_text(encoding="utf-8")
WRANGLER = (TEMPLATE / "wrangler.toml").read_text(encoding="utf-8")
DEPLOY = """npx wrangler kv namespace create HEALTH_INBOX
# Fill in the returned namespace ID in wrangler.toml.
npx wrangler secret put PUSH_TOKEN
npx wrangler secret put PULL_TOKEN
npx wrangler deploy"""
SAMPLE = json.dumps(
    {"schema": "neko_simple_v1", "date": "2026-01-01", "metrics": {"steps": 123}},
    indent=2,
)
SHORTCUT = """1. 将当前日期格式化为 yyyy-MM-dd。
2. 用「查找健康样本」查询今天的步数。只选一个来源，用「计算统计数据」求和。
3. 用「字典」动作创建 schema（文本 neko_simple_v1）、date（格式化日期）、metrics（字典，steps 为求和结果）。
4. 用「获取 URL 内容」发送该字典的 JSON。将 schema、date、metrics 添加为 JSON 请求体字段。
5. 先解锁手机手动运行并授权健康数据，再添加「闹钟停止时 → 立即运行」的个人自动化。"""
LABELS = {
    "reverse_bark": "Reverse-Bark 中继",
    "webdav": "坚果云 WebDAV",
    "dual_pull": "Reverse-Bark + 坚果云 WebDAV",
    "webhook": "直连 Webhook",
}


def copy_item(label, value, *, multiline=False, collapsed=False):
    return {
        "label": label,
        "value": value,
        "multiline": multiline,
        "collapsed": collapsed,
    }


def action(id_, label, style="secondary"):
    return {"id": id_, "label": label, "style": style}


def build_setup_guide(config, ready, pull_state, ingest_path, latest):
    mode = config["sync_mode"]
    sources = tuple(ready)
    relay = "reverse_bark" in sources
    dav = "webdav" in sources
    direct = mode == "webhook"
    configured = bool(ready) and all(ready.values())
    successful = configured and (
        bool(latest)
        if direct
        else all(
            pull_state.get(source, {}).get("last_payload_at") for source in sources
        )
    )
    failed = any(
        pull_state.get(source, {}).get("last_error")
        or pull_state.get(source, {}).get("last_test_error")
        for source in sources
    )
    prepare = {
        "id": "prepare",
        "title": "准备同步服务并保存配置",
        "status": "done" if configured else "current",
        "bullets": [],
        "copy_items": [],
        "actions": [],
    }
    mobile = {
        "id": "phone",
        "title": "配置 iPhone 快捷指令",
        "status": "done" if successful else "pending",
        "bullets": [],
        "copy_items": [
            copy_item("快捷指令动作清单", SHORTCUT, multiline=True, collapsed=True)
        ],
    }
    verify = {
        "id": "verify",
        "title": "测试连接并完成首次同步",
        "status": "warn"
        if failed
        else "done"
        if successful
        else "current"
        if configured
        else "pending",
    }
    setup = prepare["copy_items"]
    phone = mobile["copy_items"]
    if relay:
        prepare["bullets"].append(
            "创建并绑定 HEALTH_INBOX KV，生成并设置两个 Worker Secret。将 Worker 地址和 PULL_TOKEN 保存到下方表单。"
        )
        prepare["actions"].append(action("generate_relay_tokens", "生成一对读写令牌"))
        setup.extend(
            [
                copy_item(
                    "Worker 源码 worker.js", WORKER, multiline=True, collapsed=True
                ),
                copy_item(
                    "Wrangler 配置 wrangler.toml",
                    WRANGLER,
                    multiline=True,
                    collapsed=True,
                ),
                copy_item("Wrangler 部署命令", DEPLOY, multiline=True, collapsed=True),
            ]
        )
        relay_url = (
            config["relay_base_url"].rstrip("/") or "https://YOUR-WORKER.workers.dev"
        ) + "/push"
        phone.extend(
            [
                copy_item("中继推送地址（POST）", relay_url),
                copy_item("中继请求头值", "Bearer <PUSH_TOKEN>"),
                copy_item(
                    "Health Auto Export REST API 地址", relay_url + "?format=hae"
                ),
                copy_item(
                    "中继测试命令",
                    f"""curl --fail-with-body -X POST {shlex.quote(relay_url)} \\
  -H 'Authorization: Bearer <PUSH_TOKEN>' -H 'Content-Type: application/json' \\
  --data '{json.dumps(json.loads(SAMPLE), separators=(",", ":"))}'""",
                    multiline=True,
                    collapsed=True,
                ),
            ]
        )
        mobile["bullets"].append("中继使用 POST，手机填写生成时保存的 PUSH_TOKEN。")
    if dav:
        prepare["bullets"].extend(
            [
                "在坚果云网页的「账户信息 → 安全选项 → 第三方应用管理」生成应用专用密码。",
                "新建同步目录，将目录地址、账号和应用专用密码保存到下方表单。",
            ]
        )
        setup.append(
            copy_item("坚果云目录示例", "https://dav.jianguoyun.com/dav/NekoHealth/")
        )
        base = (
            config["webdav_url"].rstrip("/")
            or "https://dav.jianguoyun.com/dav/NekoHealth"
        )
        phone.extend(
            [
                copy_item("WebDAV 上传地址模板（PUT）", base + "/health-<日期>.json"),
                copy_item("WebDAV 请求头值", "Basic <Base64(邮箱:应用专用密码)>"),
            ]
        )
        mobile["bullets"].append(
            "WebDAV 使用 PUT。用快捷指令的 Base64 编码动作编码「邮箱:应用专用密码」，然后在结果前加 Basic 和一个空格。"
        )
    if direct:
        prepare["bullets"].append("生成并保存同步令牌。填写手机可访问的 HTTPS 源地址。")
        prepare["actions"].append(action("generate_ingest_token", "生成同步令牌"))
        phone.extend(
            [
                copy_item(
                    "Webhook 推送地址（POST）",
                    (config["public_base_url"].rstrip("/") or "https://YOUR-PA-HOST")
                    + ingest_path,
                ),
                copy_item("Webhook 请求头值", "Bearer <同步令牌>"),
            ]
        )
        verify["summary"] = "在手机上运行一次快捷指令，再查看最近同步时间。"
    elif relay or dav:
        verify["actions"] = [
            action("test_pull_connection", "测试拉取连接"),
            action("sync_now", "立即拉取同步", "primary"),
        ]
        verify["summary"] = "保存配置后测试远端连接，再从手机上传一份数据并立即拉取。"
    phone.extend(
        [
            copy_item("鉴权请求头名", "Authorization"),
            copy_item("Content-Type", "application/json"),
            copy_item("请求体示例", SAMPLE, multiline=True, collapsed=True),
        ]
    )
    if url := config["shortcut_install_url"]:
        mobile["links"] = [{"label": "导入 iOS 快捷指令", "url": url}]
        phone.append(copy_item("iCloud 快捷指令共享链接", url))
    return {
        "title": f"配置向导 · {LABELS[mode]}",
        "collapsed_when_ready": True,
        "steps": [
            {
                "id": "mode",
                "title": "选择同步方式",
                "status": "done",
                "summary": "在下方表单选择同步方式并保存，向导会切换到对应步骤。",
            },
            prepare,
            mobile,
            verify,
        ],
    }
