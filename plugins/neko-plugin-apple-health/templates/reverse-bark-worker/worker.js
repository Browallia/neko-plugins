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
