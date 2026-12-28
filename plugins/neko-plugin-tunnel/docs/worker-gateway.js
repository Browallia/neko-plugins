/**
 * Cloudflare Worker transparent reverse proxy + KV dynamic origin gateway for Neko PA (Plan B).
 *
 * Bindings required in Cloudflare Workers:
 *   - KV Namespace : NEKO_GATE_KV
 *   - Secret       : GATE_SECRET  (same value as neko-plugin-tunnel's origin_gateway_secret)
 *
 * Keeps a single permanent HTTPS Origin for mobile PWA installation while forwarding all HTTP
 * and SSE (/api/events) traffic transparently to the latest active *.trycloudflare.com upstream.
 */

const ORIGIN_RE = /^https:\/\/[a-z0-9][a-z0-9-]{0,62}\.trycloudflare\.com$/i;
const MAX_SKEW_SEC = 300;
const KV_KEY = "active_origin";

function hexFromBytes(buf) {
  return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function timingSafeEqualHex(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

async function verifySignature(secret, ts, origin, providedHex) {
  const key = await crypto.subtle.importKey(
    "raw",
    new TextEncoder().encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const sig = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(`${ts}.${origin}`));
  return timingSafeEqualHex(hexFromBytes(sig), (providedHex || "").toLowerCase());
}

function offlineResponse(detail) {
  return new Response(
    JSON.stringify({ status: "reconnecting", detail }),
    {
      status: 503,
      headers: {
        "Content-Type": "application/json; charset=utf-8",
        "Retry-After": "5",
        "Cache-Control": "no-store",
      },
    },
  );
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    // Control plane: atomically rotate upstream origin via HMAC-SHA256
    if (url.pathname === "/_gate/origin" && request.method === "PUT") {
      if (!env.GATE_SECRET || !env.NEKO_GATE_KV) {
        return new Response("Gateway not configured", { status: 500 });
      }
      const ts = request.headers.get("X-Neko-Timestamp") || "";
      const sig = request.headers.get("X-Neko-Signature") || "";
      const tsNum = Number(ts);
      if (!Number.isInteger(tsNum) || Math.abs(Date.now() / 1000 - tsNum) > MAX_SKEW_SEC) {
        return new Response("Invalid timestamp", { status: 401 });
      }
      let payload;
      try {
        payload = await request.json();
      } catch {
        return new Response("Invalid JSON", { status: 400 });
      }
      const origin = typeof payload?.origin === "string" ? payload.origin.trim().replace(/\/+$/, "") : "";
      if (!ORIGIN_RE.test(origin)) {
        return new Response("Invalid upstream origin", { status: 400 });
      }
      const valid = await verifySignature(env.GATE_SECRET, ts, origin, sig);
      if (!valid) {
        return new Response("Invalid signature", { status: 401 });
      }
      await env.NEKO_GATE_KV.put(KV_KEY, origin);
      return new Response(JSON.stringify({ ok: true, origin }), {
        status: 200,
        headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" },
      });
    }

    const activeOrigin = env.NEKO_GATE_KV ? await env.NEKO_GATE_KV.get(KV_KEY) : "";
    if (!activeOrigin || !ORIGIN_RE.test(activeOrigin)) {
      return offlineResponse("Host tunnel has not registered an active upstream yet.");
    }

    const upstreamUrl = new URL(url.pathname + url.search, activeOrigin);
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

    try {
      const upstream = await fetch(upstreamUrl.toString(), init);
      if (upstream.status === 530 || upstream.status === 502) {
        return offlineResponse("Upstream tunnel is reconnecting.");
      }
      const respHeaders = new Headers(upstream.headers);
      if ((respHeaders.get("content-type") || "").includes("text/event-stream")) {
        respHeaders.set("Cache-Control", "no-store");
        respHeaders.set("X-Accel-Buffering", "no");
      }
      return new Response(upstream.body, {
        status: upstream.status,
        statusText: upstream.statusText,
        headers: respHeaders,
      });
    } catch {
      return offlineResponse("Unable to reach upstream tunnel.");
    }
  },
};
