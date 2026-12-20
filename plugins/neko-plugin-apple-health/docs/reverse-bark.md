# Reverse-Bark

手机把数据先发给 Cloudflare Worker，Neko 再从 Worker 取回。需要一个 Cloudflare 账号。

## 1. 生成两个令牌

在 Neko 插件页选「Reverse-Bark」，保存方案后点「生成一对读写令牌」，把两个值分别存到密码管理器。

- `PUSH_TOKEN` 给 iPhone，手机只能提交数据。
- `PULL_TOKEN` 给 Neko，用于读取和确认数据。

![手机与 Neko 使用不同令牌访问 Worker 收件箱](./assets/reverse-bark-token-flow.webp)

## 2. 部署 Worker

1. 登录 [Cloudflare 控制台](https://dash.cloudflare.com/)，在存储区创建一个 KV 命名空间，例如 `neko-health-inbox`。
2. 在「Workers & Pages」新建 Worker，打开代码编辑器，用下方的完整源码替换示例代码。
3. 在 Worker 设置中添加 KV 绑定，绑定名填 `HEALTH_INBOX`，选择刚创建的命名空间。添加两个 Secret，分别命名为 `PUSH_TOKEN` 和 `PULL_TOKEN`，填入第一步保存的两个值。
4. 部署 Worker，复制它的 HTTPS 地址。

![Worker 中 HEALTH_INBOX 的绑定和两个 Secret](./assets/cf-worker-kv-and-secrets.webp)

### Worker 源码

```js
const TTL_SECONDS = 7 * 24 * 60 * 60;
const MAX_BODY = 2 * 1024 * 1024;
const MAX_PULL_BYTES = 4 * 1024 * 1024;
const MAX_CURSOR_LENGTH = 2048;
// Allow for JSON escaping of every cursor code unit plus the response fields.
const MAX_PAGE_ITEMS_BYTES = MAX_PULL_BYTES - (6 * MAX_CURSOR_LENGTH + 128);
const MESSAGE_ID = /^msg:[0-9]{13}:[0-9a-f]{8}$/;
const encoder = new TextEncoder();

function reply(body, status = 200) {
  return Response.json(body, { status, headers: { "Cache-Control": "no-store" } });
}

function fail(error, status) {
  return reply({ ok: false, error }, status);
}

async function readText(request, limit) {
  if (Number(request.headers.get("Content-Length")) > limit) throw new RangeError();
  if (!request.body) return "";
  const reader = request.body.getReader();
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let size = 0;
  let text = "";
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) return text + decoder.decode();
      size += value.byteLength;
      if (size > limit) throw new RangeError();
      text += decoder.decode(value, { stream: true });
    }
  } finally {
    await reader.cancel().catch(() => {});
  }
}

async function authorized(header, token) {
  if (!header?.startsWith("Bearer ") || header.length > 256) return false;
  const [actual, expected] = await Promise.all([header.slice(7), token].map(
    (value) => crypto.subtle.digest("SHA-256", encoder.encode(value)),
  ));
  return crypto.subtle.timingSafeEqual(actual, expected);
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const route = request.method + " " + url.pathname;
    if (!["POST /push", "GET /pull", "POST /ack", "GET /health"].includes(route)) {
      return fail("not_found", 404);
    }
    const { PUSH_TOKEN, PULL_TOKEN, HEALTH_INBOX } = env;
    const validToken = (value) => typeof value === "string" && /^[A-Za-z0-9_-]{24,128}$/.test(value);
    if (!HEALTH_INBOX || !validToken(PUSH_TOKEN) || !validToken(PULL_TOKEN) || PUSH_TOKEN === PULL_TOKEN) {
      return fail("invalid_configuration", 500);
    }
    if (!await authorized(request.headers.get("Authorization"), route === "POST /push" ? PUSH_TOKEN : PULL_TOKEN)) {
      return fail("unauthorized", 401);
    }

    try {
      if (route === "POST /push") {
        const format = url.searchParams.get("format") ?? "auto";
        if (!["auto", "hae", "simple"].includes(format)) return fail("invalid_format", 400);
        let payload;
        try {
          payload = await readText(request, MAX_BODY);
          const parsed = JSON.parse(payload);
          if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return fail("invalid_payload", 400);
        } catch (error) {
          return error instanceof RangeError ? fail("too_large", 413) : fail("invalid_json", 400);
        }
        const now = new Date();
        const id = `msg:${String(now.getTime()).padStart(13, "0")}:${crypto.randomUUID().slice(0, 8)}`;
        const envelope = JSON.stringify({ id, received_at: now.toISOString(), format });
        await HEALTH_INBOX.put(id, envelope.slice(0, -1) + ',"payload":' + payload + "}", {
          expirationTtl: TTL_SECONDS,
        });
        return reply({ ok: true, id, expires_in: TTL_SECONDS }, 201);
      }

      if (route === "POST /ack") {
        let ids;
        try {
          ({ ids } = JSON.parse(await readText(request, 4096)));
        } catch {
          return fail("invalid_ids", 400);
        }
        if (!Array.isArray(ids) || ids.length < 1 || ids.length > 50 ||
          ids.some((id) => typeof id !== "string" || !MESSAGE_ID.test(id))) {
          return fail("invalid_ids", 400);
        }
        const unique = [...new Set(ids)];
        await Promise.all(unique.map((id) => HEALTH_INBOX.delete(id)));
        return reply({ ok: true, deleted: unique.length });
      }

      const health = route === "GET /health";
      const requested = url.searchParams.get("limit") ?? "20";
      if (!health && !/^[1-9][0-9]*$/.test(requested)) return fail("invalid_limit", 400);
      const cursor = url.searchParams.get("cursor");
      if (!health && cursor && cursor.length > MAX_CURSOR_LENGTH) return fail("invalid_cursor", 400);
      const options = {
        prefix: "msg:",
        limit: health ? 1 : Math.min(Number(requested), 50),
        ...(!health && cursor ? { cursor } : {}),
      };
      const page = await HEALTH_INBOX.list(options);
      if (health) return reply({ ok: true, service: "neko-health-relay", version: "1", pending: page.keys.length });
      const items = [];
      let size = 0;
      let truncated = false;
      let scanned = 0;
      for (const { name } of page.keys) {
        scanned += 1;
        if (!MESSAGE_ID.test(name)) continue;
        const value = await HEALTH_INBOX.get(name);
        if (value == null) continue;
        let envelope;
        try {
          const parsed = JSON.parse(value);
          if (parsed?.id !== name || !Object.hasOwn(parsed, "payload")) throw new Error();
          envelope = value;
        } catch {
          envelope = JSON.stringify({ id: name, format: "auto", payload: null });
        }
        let bytes = encoder.encode(envelope).byteLength + 1;
        if (bytes > MAX_PAGE_ITEMS_BYTES) {
          envelope = JSON.stringify({ id: name, format: "auto", payload: null });
          bytes = encoder.encode(envelope).byteLength + 1;
        }
        if (size + bytes > MAX_PAGE_ITEMS_BYTES) {
          truncated = true;
          break;
        }
        items.push(envelope);
        size += bytes;
      }
      // When the byte cap cuts a page short, obtain the cursor at the last
      // inspected key. Stale KV listings can otherwise hide later messages.
      const next = truncated
        ? (await HEALTH_INBOX.list({ ...options, limit: scanned - 1 })).cursor
        : page.cursor;
      if (next && next.length > MAX_CURSOR_LENGTH) return fail("inbox_unavailable", 503);
      const paging = JSON.stringify({
        ok: true,
        has_more: truncated || !page.list_complete,
        ...((truncated || !page.list_complete) && next ? { cursor: next } : {}),
      });
      return new Response(paging.slice(0, -1) + ',"items":[' + items.join(",") + "]}", {
        headers: { "Content-Type": "application/json", "Cache-Control": "no-store" },
      });
    } catch {
      return fail("inbox_unavailable", 503);
    }
  },
};
```

也可用 Wrangler，先把上面的代码存为 `worker.js`，按下面内容创建同级的 `wrangler.toml`。

```toml
name = "neko-health-relay"
main = "worker.js"
compatibility_date = "2026-01-01"

[[kv_namespaces]]
binding = "HEALTH_INBOX"
id = "<REPLACE_WITH_YOUR_KV_NAMESPACE_ID>"
```

登录 Wrangler，创建 KV，将返回的 ID 填进 `wrangler.toml`，再部署并按提示输入两个 Secret。

```sh
npx wrangler login
npx wrangler kv namespace create HEALTH_INBOX
# 把返回的 namespace ID 填入 wrangler.toml 后继续
npx wrangler deploy
npx wrangler secret put PUSH_TOKEN
npx wrangler secret put PULL_TOKEN
```

## 3. 回到 Neko 验证

把 Worker HTTPS 地址（例如 `https://neko-health-relay.example.workers.dev`）和 `PULL_TOKEN` 填到插件页，点「保存配置 → 测试拉取连接」。按 [iPhone 快捷指令](./shortcuts.md) 设置手机端，用 `PUSH_TOKEN` 发送一条数据后，回 Neko 点「立即拉取同步」。

![从保存到验证成功的三个操作](./assets/neko-sync-verify-card.webp)

如果连接测试提示 401，检查 Worker 与 Neko 中的 `PULL_TOKEN` 是否一致。手机返回 401 时，核对的是 `PUSH_TOKEN`。Worker 中待同步的数据最多保留七天。
