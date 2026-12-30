/**
 * Neko PA — Zero-Domain Fixed Origin Gateway (Cloudflare Worker + Durable Object)
 *
 * Keeps a single fixed HTTPS entry point (e.g. https://neko-gate.<you>.workers.dev)
 * pointing to the latest ephemeral Cloudflare Quick Tunnel origin with strongly
 * consistent, atomic, monotonically ordered updates.
 *
 * Deploy (`wrangler.toml`):
 *   [[durable_objects.bindings]]
 *   name = "NEKO_GATE_DO"
 *   class_name = "NekoOriginGate"
 *
 *   [[migrations]]
 *   tag = "v1"
 *   new_sqlite_classes = ["NekoOriginGate"]
 *
 *   # Set secret: wrangler secret put NEKO_GATE_SECRET   (32+ random characters)
 *
 * Security & Consistency:
 *   - Updates require HMAC-SHA256(secret, `${ts}.${seq}.${nonce}.${origin}`).
 *   - Enforces +/- 5-minute clock skew and strict `https://*.trycloudflare.com` allowlist.
 *   - A single Durable Object (`NekoOriginGate`) serializes all updates and commits
 *     replay-nonce consumption, monotonic `(ts, seq)` order checks, and origin switch
 *     in one atomic `storage.transaction(...)`.
 *   - Data plane reads authoritative origin directly from the Durable Object, locks
 *     the upstream host against `//host` path overrides, and passes through 101 WebSocket
 *     upgrades intact.
 */

const STATE_KEY = "gate_state";
const MAX_SKEW_SEC = 300;
const NONCE_TTL_SEC = MAX_SKEW_SEC * 2 + 60;
const TRY_CF_RE = /^https:\/\/[a-z0-9][a-z0-9-]{0,62}\.trycloudflare\.com$/i;
const NONCE_RE = /^[a-f0-9]{16,64}$/i;

export async function hmacHex(secret, message) {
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

export class NekoOriginGate {
  constructor(state, env) {
    this.state = state;
    this.env = env;
    this._serial = Promise.resolve();
  }

  _enqueue(fn) {
    const run = this._serial.then(fn, fn);
    this._serial = run.then(
      () => undefined,
      () => undefined,
    );
    return run;
  }

  async _readAuthoritativeOrigin() {
    const stored = await this.state.storage.get(STATE_KEY);
    const origin = typeof stored?.origin === "string" ? stored.origin : "";
    return TRY_CF_RE.test(origin) ? origin : "";
  }

  async _applyUpdate({ origin, ts, seq, nonce, now }) {
    return this._enqueue(async () => {
      try {
        return await this.state.storage.transaction(async (txn) => {
          const prev = (await txn.get(STATE_KEY)) || {
            origin: "",
            lastTs: 0,
            lastSeq: 0,
            nonces: {},
          };
          const activeNonces = {};
          for (const [key, expiresAt] of Object.entries(prev.nonces || {})) {
            if (typeof expiresAt === "number" && expiresAt > now) {
              activeNonces[key] = expiresAt;
            }
          }
          const nonceKey = nonce.toLowerCase();
          if (Object.prototype.hasOwnProperty.call(activeNonces, nonceKey)) {
            return { ok: false, status: 409, error: "Replay detected" };
          }
          if (ts < (prev.lastTs || 0) || seq <= (prev.lastSeq || 0)) {
            return {
              ok: false,
              status: 409,
              error: "stale_update",
              last_ts: prev.lastTs,
              last_seq: prev.lastSeq,
            };
          }
          activeNonces[nonceKey] = now + NONCE_TTL_SEC;
          const nextState = {
            origin,
            lastTs: ts,
            lastSeq: seq,
            nonces: activeNonces,
          };
          await txn.put(STATE_KEY, nextState);
          return {
            ok: true,
            status: 200,
            origin,
            seq,
            updated_at: now,
          };
        });
      } catch {
        return { ok: false, status: 500, error: "Storage write failed" };
      }
    });
  }

  async fetch(request) {
    const url = new URL(request.url);
    if (url.pathname === "/_internal/origin" && request.method === "GET") {
      const origin = await this._readAuthoritativeOrigin();
      return Response.json({ origin });
    }
    if (url.pathname === "/_internal/origin" && request.method === "PUT") {
      let body;
      try {
        body = await request.json();
      } catch {
        return new Response("Invalid JSON", { status: 400 });
      }
      const result = await this._applyUpdate(body);
      if (!result.ok) {
        // Only the Worker's signature-verified PUT reaches this internal endpoint.
        if (result.error === "stale_update") {
          const { error, last_ts, last_seq } = result;
          return Response.json({ error, last_ts, last_seq }, { status: 409 });
        }
        return new Response(result.error, { status: result.status });
      }
      return Response.json({
        ok: true,
        origin: result.origin,
        seq: result.seq,
        updated_at: result.updated_at,
      });
    }
    return new Response("Not found", { status: 404 });
  }
}

function getGateStub(env) {
  if (!env?.NEKO_GATE_DO) {
    return null;
  }
  const id = env.NEKO_GATE_DO.idFromName("default");
  return env.NEKO_GATE_DO.get(id);
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const stub = getGateStub(env);
    if (!stub) {
      return new Response("Gateway Durable Object binding not configured", {
        status: 500,
      });
    }

    // Control plane: PUT /_gate/origin
    if (url.pathname === "/_gate/origin" && request.method === "PUT") {
      const secret = env.NEKO_GATE_SECRET || "";
      if (!secret || secret.length < 16) {
        return new Response("Gateway secret not configured", { status: 500 });
      }
      const tsHeader = request.headers.get("X-Neko-Timestamp") || "";
      const seqHeader = request.headers.get("X-Neko-Seq") || "";
      const nonce = request.headers.get("X-Neko-Nonce") || "";
      const sig = request.headers.get("X-Neko-Signature") || "";
      const now = Math.floor(Date.now() / 1000);
      const ts = Number(tsHeader);
      const seq = Number(seqHeader);
      if (
        !Number.isSafeInteger(ts) ||
        Math.abs(now - ts) > MAX_SKEW_SEC ||
        !Number.isSafeInteger(seq) ||
        seq <= 0 ||
        !NONCE_RE.test(nonce)
      ) {
        return new Response("Invalid timestamp, sequence, or nonce", {
          status: 401,
        });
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
      if (
        payload?.ts !== ts ||
        payload?.seq !== seq ||
        String(payload?.nonce || "") !== nonce
      ) {
        return new Response("Header and payload mismatch", { status: 400 });
      }
      const expected = await hmacHex(secret, `${ts}.${seq}.${nonce}.${origin}`);
      if (!timingSafeEqual(sig.toLowerCase(), expected)) {
        return new Response("Invalid signature", { status: 403 });
      }
      return stub.fetch("https://gate.internal/_internal/origin", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ origin, ts, seq, nonce, now }),
      });
    }

    // Data plane: read authoritative origin from Durable Object and reverse proxy
    const originResp = await stub.fetch(
      "https://gate.internal/_internal/origin",
      { method: "GET" },
    );
    const originData = originResp.ok ? await originResp.json() : {};
    const origin = String(originData?.origin || "");
    if (!origin || !TRY_CF_RE.test(origin)) {
      return new Response(
        "Neko host is currently reconnecting. Please refresh in a few seconds.",
        {
          status: 503,
          headers: {
            "Content-Type": "text/plain; charset=utf-8",
            "Retry-After": "5",
          },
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
    const location = respHeaders.get("Location");
    if (
      location &&
      (location.startsWith("//") || /^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(location))
    ) {
      try {
        const parsed = new URL(location, upstreamUrl);
        if (
          parsed.protocol === upstreamUrl.protocol &&
          parsed.origin === upstreamUrl.origin
        ) {
          respHeaders.set(
            "Location",
            `${url.origin}${parsed.pathname}${parsed.search}${parsed.hash}`,
          );
        }
      } catch {
        // Leave malformed redirects untouched.
      }
    }
    return new Response(upstreamResp.body, {
      status: upstreamResp.status,
      statusText: upstreamResp.statusText,
      headers: respHeaders,
    });
  },
};
