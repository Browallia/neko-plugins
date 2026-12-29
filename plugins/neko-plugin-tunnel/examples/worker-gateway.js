/**
 * Neko PA — Zero-Domain Fixed Origin Gateway (Cloudflare Worker + KV)
 *
 * Keeps a single fixed HTTPS entry point (e.g. https://neko-gate.<you>.workers.dev)
 * pointing to the latest ephemeral Cloudflare Quick Tunnel origin.
 *
 * Deploy:
 *   1. Create a Cloudflare Worker and bind a KV namespace named `NEKO_GATE_KV`.
 *   2. Add a Worker Secret named `NEKO_GATE_SECRET` (32+ random characters).
 *   3. Paste this file into the Worker editor and deploy.
 *   4. In Neko -> 家庭主机远程连接 -> Cloudflare 配置:
 *        - origin_gateway_url    = https://neko-gate.<you>.workers.dev
 *        - origin_gateway_secret = <same NEKO_GATE_SECRET>
 *
 * Security:
 *   - Origin updates require HMAC-SHA256(secret, `${ts}.${nonce}.${origin}`)
 *   - Enforces +/- 5-minute clock skew, monotonic timestamp / replay-nonce KV check,
 *     and strict `https://*.trycloudflare.com` origin allowlist.
 *   - Proxies HTTP, SSE (/api/events), and WebSocket upgrades transparently.
 */

const ORIGIN_KEY = "current_origin";
const NONCE_PREFIX = "seen_nonce:";
const MAX_SKEW_SEC = 300;
const NONCE_TTL_SEC = MAX_SKEW_SEC * 2 + 60;
const TRY_CF_RE = /^https:\/\/[a-z0-9][a-z0-9-]{0,62}\.trycloudflare\.com$/i;
const NONCE_RE = /^[a-f0-9]{16,64}$/i;

async function hmacHex(secret, message) {
  const enc = new TextEncoder();
  const key = await crypto.subtle.importKey(
    "raw",
    enc.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const sig = await crypto.subtle.sign("HMAC", key, enc.encode(message));
  return [...new Uint8Array(sig)]
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

function timingSafeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) {
    return false;
  }
  let diff = 0;
  for (let i = 0; i < a.length; i += 1) {
    diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  }
  return diff === 0;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    // Control plane: PUT /_gate/origin
    if (url.pathname === "/_gate/origin" && request.method === "PUT") {
      const secret = env.NEKO_GATE_SECRET || "";
      if (!secret || secret.length < 16) {
        return new Response("Gateway secret not configured", { status: 500 });
      }
      const ts = request.headers.get("X-Neko-Timestamp") || "";
      const nonce = request.headers.get("X-Neko-Nonce") || "";
      const sig = request.headers.get("X-Neko-Signature") || "";
      const now = Math.floor(Date.now() / 1000);
      const tsNum = Number(ts);
      if (
        !Number.isFinite(tsNum) ||
        Math.abs(now - tsNum) > MAX_SKEW_SEC ||
        !NONCE_RE.test(nonce)
      ) {
        return new Response("Invalid timestamp or nonce", { status: 401 });
      }
      let payload;
      try {
        payload = await request.json();
      } catch {
        return new Response("Invalid JSON", { status: 400 });
      }
      const origin = String(payload?.origin || "").trim().replace(/\/+$/, "");
      if (!TRY_CF_RE.test(origin)) {
        return new Response("Origin must be https://*.trycloudflare.com", {
          status: 400,
        });
      }
      const expected = await hmacHex(secret, `${ts}.${nonce}.${origin}`);
      if (!timingSafeEqual(sig.toLowerCase(), expected)) {
        return new Response("Invalid signature", { status: 403 });
      }
      const nonceKey = `${NONCE_PREFIX}${nonce.toLowerCase()}`;
      if (await env.NEKO_GATE_KV.get(nonceKey)) {
        return new Response("Replay detected", { status: 409 });
      }
      await env.NEKO_GATE_KV.put(nonceKey, ts, { expirationTtl: NONCE_TTL_SEC });
      await env.NEKO_GATE_KV.put(ORIGIN_KEY, origin);
      return Response.json({ ok: true, origin, updated_at: now });
    }

    // Data plane: reverse proxy to the active Quick Tunnel origin
    const origin = await env.NEKO_GATE_KV.get(ORIGIN_KEY);
    if (!origin || !TRY_CF_RE.test(origin)) {
      return new Response(
        "Neko host is currently reconnecting. Please refresh in a few seconds.",
        {
          status: 503,
          headers: { "Content-Type": "text/plain; charset=utf-8", "Retry-After": "5" },
        },
      );
    }

    // Construct from origin first and assign pathname/search so paths like
    // `//outside.example/...` can never override the destination host.
    const upstreamUrl = new URL(origin);
    upstreamUrl.pathname = url.pathname;
    upstreamUrl.search = url.search;
    const headers = new Headers(request.headers);
    headers.set("Host", upstreamUrl.host);
    headers.set("X-Forwarded-Host", url.host);
    headers.set("X-Forwarded-Proto", "https");

    const init = {
      method: request.method,
      headers,
      redirect: "manual",
    };
    if (request.method !== "GET" && request.method !== "HEAD") {
      init.body = request.body;
    }

    const upstreamResp = await fetch(upstreamUrl.toString(), init);
    if (upstreamResp.status === 101) {
      return upstreamResp;
    }
    const respHeaders = new Headers(upstreamResp.headers);
    // Rewrite upstream Location redirects back onto the fixed gateway host
    const location = respHeaders.get("Location");
    if (location && location.startsWith(origin)) {
      respHeaders.set("Location", `${url.origin}${location.slice(origin.length)}`);
    }
    return new Response(upstreamResp.body, {
      status: upstreamResp.status,
      statusText: upstreamResp.statusText,
      headers: respHeaders,
    });
  },
};
