import assert from "node:assert/strict";
import test from "node:test";

import worker, {
  NekoOriginGate,
  hmacHex,
} from "../plugins/neko-plugin-tunnel/examples/worker-gateway.js";

class MockTransactionalStorage {
  constructor() {
    this.data = new Map();
    this.failNextPut = false;
    this.putDelayMs = 0;
  }

  async get(key) {
    const val = this.data.get(key);
    return val === undefined ? undefined : structuredClone(val);
  }

  async transaction(closure) {
    const snapshot = new Map(
      [...this.data.entries()].map(([k, v]) => [k, structuredClone(v)]),
    );
    const staged = new Map(
      [...this.data.entries()].map(([k, v]) => [k, structuredClone(v)]),
    );
    const txn = {
      get: async (key) => {
        if (this.putDelayMs > 0) {
          await new Promise((r) => setTimeout(r, this.putDelayMs));
        }
        const val = staged.get(key);
        return val === undefined ? undefined : structuredClone(val);
      },
      put: async (key, value) => {
        if (this.putDelayMs > 0) {
          await new Promise((r) => setTimeout(r, this.putDelayMs));
        }
        if (this.failNextPut) {
          this.failNextPut = false;
          throw new Error("Simulated Durable Object storage I/O error");
        }
        staged.set(key, structuredClone(value));
      },
    };
    try {
      const result = await closure(txn);
      this.data = staged;
      return result;
    } catch (err) {
      this.data = snapshot;
      throw err;
    }
  }
}

function makeEnv(
  secret = "super-secret-gateway-key-1234567890",
  storage = new MockTransactionalStorage(),
) {
  const gate = new NekoOriginGate({ storage }, {});
  const env = {
    NEKO_GATE_SECRET: secret,
    NEKO_GATE_DO: {
      idFromName(name) {
        return name;
      },
      get() {
        return {
          fetch: (url, init) => gate.fetch(new Request(url, init)),
        };
      },
    },
  };
  return { env, storage, secret };
}

async function makeSignedPut({
  secret,
  origin,
  ts = Math.floor(Date.now() / 1000),
  seq = Date.now(),
  nonce = "0123456789abcdef0123456789abcdef",
}) {
  const sig = await hmacHex(secret, `${ts}.${seq}.${nonce}.${origin}`);
  return new Request("https://neko-gate.example.workers.dev/_gate/origin", {
    method: "PUT",
    headers: {
      "Content-Type": "application/json",
      "X-Neko-Timestamp": String(ts),
      "X-Neko-Seq": String(seq),
      "X-Neko-Nonce": nonce,
      "X-Neko-Signature": sig,
    },
    body: JSON.stringify({ origin, ts, seq, nonce }),
  });
}

test("worker-gateway proxies data plane, prevents //host open-proxy override, and passes 101 upgrades", async () => {
  const { env, secret } = makeEnv();
  const putReq = await makeSignedPut({
    secret,
    origin: "https://origin-a.trycloudflare.com",
    seq: 1001,
    nonce: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  });
  const putResp = await worker.fetch(putReq, env);
  assert.equal(putResp.status, 200);
  const putJson = await putResp.json();
  assert.equal(putJson.origin, "https://origin-a.trycloudflare.com");

  const origFetch = globalThis.fetch;
  const seenUrls = [];
  try {
    globalThis.fetch = async (targetUrl) => {
      seenUrls.push(String(targetUrl));
      if (String(targetUrl).endsWith("/ws")) {
        return { status: 101, webSocket: { fakeHandle: true }, headers: new Headers() };
      }
      if (String(targetUrl).includes("redirect")) {
        return new Response(null, {
          status: 302,
          headers: { Location: "https://origin-a.trycloudflare.com/login" },
        });
      }
      return new Response("ok", { status: 200 });
    };

    // Normal proxy + Location rewrite
    const r1 = await worker.fetch(
      new Request("https://neko-gate.example.workers.dev/redirect?x=1"),
      env,
    );
    assert.equal(r1.status, 302);
    assert.equal(
      r1.headers.get("Location"),
      "https://neko-gate.example.workers.dev/login",
    );
    assert.equal(seenUrls.at(-1), "https://origin-a.trycloudflare.com/redirect?x=1");

    // Path starting with //outside.example must stay locked to authoritative origin
    const r2 = await worker.fetch(
      new Request("https://neko-gate.example.workers.dev//outside.example/api/events"),
      env,
    );
    assert.equal(r2.status, 200);
    assert.equal(new URL(seenUrls.at(-1)).host, "origin-a.trycloudflare.com");

    // 101 WebSocket upgrade returned directly with webSocket handle preserved
    const r3 = await worker.fetch(
      new Request("https://neko-gate.example.workers.dev/ws"),
      env,
    );
    assert.equal(r3.status, 101);
    assert.deepEqual(r3.webSocket, { fakeHandle: true });
  } finally {
    globalThis.fetch = origFetch;
  }
});

test("worker-gateway rewrites absolute and protocol-relative redirects only from the exact tunnel origin", async (t) => {
  const { env, secret } = makeEnv();
  const origin = "https://a.trycloudflare.com";
  const gateway = "https://gw.example.com";
  const put = await worker.fetch(await makeSignedPut({ secret, origin }), env);
  assert.equal(put.status, 200);

  let location;
  t.mock.method(globalThis, "fetch", async () =>
    new Response(null, { status: 302, headers: { Location: location } }),
  );
  for (const [upstream, expected] of [
    [`${origin}/login?next=1#top`, `${gateway}/login?next=1#top`],
    ["//a.trycloudflare.com/path", `${gateway}/path`],
    ["//a.trycloudflare.com/login?q=x#top", `${gateway}/login?q=x#top`],
    ["//a.trycloudflare.com.evil.com/path", "//a.trycloudflare.com.evil.com/path"],
    [`${origin}.evil.com/phish`, `${origin}.evil.com/phish`],
    [`${origin}:8443/login`, `${origin}:8443/login`],
    ["http://a.trycloudflare.com/login", "http://a.trycloudflare.com/login"],
    [`blob:${origin}/id`, `blob:${origin}/id`],
    ["/relative/path", "/relative/path"],
    ["login", "login"],
    ["//[invalid", "//[invalid"],
  ]) {
    location = upstream;
    const response = await worker.fetch(new Request(gateway), env);
    assert.equal(response.headers.get("Location"), expected);
  }
});

test("only signed stale updates can resync after restart and clock rollback", async () => {
  const { env, storage, secret } = makeEnv();
  const now = Math.floor(Date.now() / 1000);
  const initial = await makeSignedPut({
    secret,
    origin: "https://old.trycloudflare.com",
    ts: now,
    seq: 9000,
  });
  assert.equal((await worker.fetch(initial, env)).status, 200);

  const restarted = makeEnv(secret, storage).env;
  const stale = {
    secret,
    origin: "https://new.trycloudflare.com",
    ts: now - 60,
    seq: 1,
    nonce: "11111111111111111111111111111111",
  };
  const unsigned = await makeSignedPut({ ...stale, secret: "wrong-key" });
  const denied = await worker.fetch(unsigned, restarted);
  assert.equal(denied.status, 403);
  assert.doesNotMatch(await denied.text(), /last_ts|last_seq|9000/);

  const response = await worker.fetch(await makeSignedPut(stale), restarted);
  assert.equal(response.status, 409);
  const cursor = await response.json();
  assert.deepEqual(cursor, { error: "stale_update", last_ts: now, last_seq: 9000 });
  assert.equal((await storage.get("gate_state")).origin, "https://old.trycloudflare.com");

  const retry = await makeSignedPut({
    ...stale,
    ts: Math.max(stale.ts, cursor.last_ts),
    seq: Math.max(stale.seq, cursor.last_seq) + 1,
    nonce: "22222222222222222222222222222222",
  });
  assert.equal((await worker.fetch(retry, restarted)).status, 200);
  const finalState = await storage.get("gate_state");
  assert.equal(finalState.origin, stale.origin);
  assert.equal(finalState.lastSeq, 9001);
});

test("worker-gateway Durable Object enforces atomic single-use nonce under concurrent replay", async () => {
  const { env, storage, secret } = makeEnv();
  storage.putDelayMs = 15;
  const now = Math.floor(Date.now() / 1000);
  const requests = await Promise.all(
    Array.from({ length: 5 }, () =>
      makeSignedPut({
        secret,
        origin: "https://replay-race.trycloudflare.com",
        ts: now,
        seq: 2001,
        nonce: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      }),
    ),
  );
  const responses = await Promise.all(requests.map((req) => worker.fetch(req, env)));
  const statuses = responses.map((r) => r.status).sort();
  assert.deepEqual(statuses, [200, 409, 409, 409, 409]);
});

test("worker-gateway rejects out-of-order stale updates within the clock-skew window and races safely", async () => {
  const { env, storage, secret } = makeEnv();
  storage.putDelayMs = 10;
  const now = Math.floor(Date.now() / 1000);

  // Newer update lands first
  const newer = await makeSignedPut({
    secret,
    origin: "https://newer-tunnel.trycloudflare.com",
    ts: now,
    seq: 5000,
    nonce: "cccccccccccccccccccccccccccccccc",
  });
  assert.equal((await worker.fetch(newer, env)).status, 200);

  // Older valid signed update within 5-minute window must be rejected (409) and never overwrite newer origin
  const olderTs = await makeSignedPut({
    secret,
    origin: "https://older-tunnel.trycloudflare.com",
    ts: now - 30,
    seq: 5001,
    nonce: "dddddddddddddddddddddddddddddddd",
  });
  assert.equal((await worker.fetch(olderTs, env)).status, 409);

  // Same timestamp but lower/equal seq must also be rejected
  const olderSeq = await makeSignedPut({
    secret,
    origin: "https://older-seq.trycloudflare.com",
    ts: now,
    seq: 5000,
    nonce: "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
  });
  const conflict = await worker.fetch(olderSeq, env);
  assert.equal(conflict.status, 409);
  assert.deepEqual(await conflict.json(), {
    error: "stale_update",
    last_ts: now,
    last_seq: 5000,
  });

  // Concurrent race between seq=6000 and seq=7000 must always converge to seq=7000
  const raceA = await makeSignedPut({
    secret,
    origin: "https://race-6000.trycloudflare.com",
    ts: now,
    seq: 6000,
    nonce: "f1111111111111111111111111111111",
  });
  const raceB = await makeSignedPut({
    secret,
    origin: "https://race-7000.trycloudflare.com",
    ts: now,
    seq: 7000,
    nonce: "f2222222222222222222222222222222",
  });
  await Promise.all([worker.fetch(raceB, env), worker.fetch(raceA, env)]);
  const finalState = await storage.get("gate_state");
  assert.equal(finalState.origin, "https://race-7000.trycloudflare.com");
  assert.equal(finalState.lastSeq, 7000);
});

test("worker-gateway rolls back transaction atomically on storage write failure without consuming nonce", async () => {
  const { env, storage, secret } = makeEnv();
  const now = Math.floor(Date.now() / 1000);

  const first = await makeSignedPut({
    secret,
    origin: "https://initial-ok.trycloudflare.com",
    ts: now,
    seq: 8000,
    nonce: "11111111111111111111111111111111",
  });
  assert.equal((await worker.fetch(first, env)).status, 200);

  // Inject failure on next write
  storage.failNextPut = true;
  const failingParams = {
    secret,
    origin: "https://after-retry.trycloudflare.com",
    ts: now,
    seq: 8001,
    nonce: "22222222222222222222222222222222",
  };
  const failedResp = await worker.fetch(await makeSignedPut(failingParams), env);
  assert.equal(failedResp.status, 500);

  // Previous authoritative origin remains intact and nonce was NOT consumed
  const afterFail = await storage.get("gate_state");
  assert.equal(afterFail.origin, "https://initial-ok.trycloudflare.com");
  assert.equal(afterFail.lastSeq, 8000);
  assert.equal(
    Object.prototype.hasOwnProperty.call(
      afterFail.nonces,
      "22222222222222222222222222222222",
    ),
    false,
  );

  // Retrying the exact same signed request after storage recovers succeeds cleanly
  const retryResp = await worker.fetch(await makeSignedPut(failingParams), env);
  assert.equal(retryResp.status, 200);
  const afterRetry = await storage.get("gate_state");
  assert.equal(afterRetry.origin, "https://after-retry.trycloudflare.com");
  assert.equal(afterRetry.lastSeq, 8001);
});
