import assert from "node:assert/strict";
import { timingSafeEqual } from "node:crypto";
import { readFile } from "node:fs/promises";
import test from "node:test";

const source = await readFile(new URL(
  "../plugins/neko-plugin-apple-health/templates/reverse-bark-worker/worker.js", import.meta.url,
));
const { default: worker } = await import(`data:text/javascript;base64,${source.toString("base64")}`);
// Cloudflare adds timingSafeEqual to SubtleCrypto. Use Node's native equivalent.
crypto.subtle.timingSafeEqual = (left, right) =>
  timingSafeEqual(new Uint8Array(left), new Uint8Array(right));

const PUSH = "push-test-token-1234567890123";
const PULL = "pull-test-token-1234567890123";

function fixture() {
  const values = new Map();
  const expiry = new Map();
  const env = {
    PUSH_TOKEN: PUSH,
    PULL_TOKEN: PULL,
    HEALTH_INBOX: {
      async put(key, value, options) {
        values.set(key, value);
        expiry.set(key, options.expirationTtl);
      },
      async list({ prefix, limit, cursor }) {
        const keys = [...values.keys()].filter((key) => key.startsWith(prefix)).sort();
        const start = cursor ? keys.findIndex((key) => key > cursor) : 0;
        const page = start < 0 ? [] : keys.slice(start, start + limit);
        const done = start < 0 || start + limit >= keys.length;
        return { keys: page.map((name) => ({ name })), list_complete: done, cursor: done ? undefined : page.at(-1) };
      },
      async get(key) { return values.get(key); },
      async delete(key) { values.delete(key); },
    },
  };
  return {
    values, expiry, env,
    request(method, path, token, body) {
      return worker.fetch(new Request("https://relay.example" + path, {
        method, body, headers: { Authorization: "Bearer " + token },
      }), env);
    },
  };
}

test("read/write tokens are isolated and acknowledgement follows non-destructive pull", async () => {
  const { request, values, expiry, env } = fixture();
  const payload = { schema: "neko_simple_v1", date: "2026-12-18", metrics: { steps: 955 } };
  assert.equal((await request("POST", "/push", PULL, "{}")).status, 401);
  for (const path of ["/health", "/pull"]) {
    assert.equal((await request("GET", path, PUSH)).status, 401);
  }
  assert.equal((await request("POST", "/ack", PUSH, "{}")).status, 401);
  const accepted = await request("POST", "/push?format=simple", PUSH, JSON.stringify(payload));
  assert.equal(accepted.status, 201);
  const { id, expires_in } = await accepted.json();
  assert.match(id, /^msg:\d{13}:[a-f0-9]{8}$/);
  assert.equal(expires_in, 604800);
  assert.equal(expiry.get(id), 604800);
  const pull = await request("GET", "/pull", PULL);
  assert.equal(pull.headers.get("Cache-Control"), "no-store");
  const { items } = await pull.json();
  assert.equal(items[0].id, id);
  assert.equal(items[0].format, "simple");
  assert.deepEqual(items[0].payload, payload);
  assert.equal(values.size, 1);
  assert.equal((await request("POST", "/ack", PULL, '{"ids":["unrelated"]}')).status, 400);
  assert.equal(values.size, 1);
  const ack = JSON.stringify({ ids: [id] });
  assert.deepEqual(await (await request("POST", "/ack", PULL, ack)).json(), { ok: true, deleted: 1 });
  assert.equal((await request("POST", "/ack", PULL, ack)).status, 200);
  assert.equal((await (await request("GET", "/pull", PULL)).json()).items.length, 0);
  assert.equal((await (await request("GET", "/health", PULL)).json()).version, "1");
  env.PULL_TOKEN = PUSH;
  assert.equal((await request("GET", "/pull", PUSH)).status, 500);
});

test("body limits and byte-capped pagination preserve subsequent messages", async () => {
  const { request, values } = fixture();
  assert.equal((await request("POST", "/push", PUSH, "{")).status, 400);
  assert.equal((await request("POST", "/push", PUSH, JSON.stringify({ text: "a".repeat(2097152) }))).status, 413);
  for (let i = 0; i < 4; i += 1) {
    const id = `msg:1797552000000:${String(i).padStart(8, "0")}`;
    values.set(id, JSON.stringify({ id, format: "auto", payload: { text: "a".repeat(1_700_000) } }));
  }
  const first = await (await request("GET", "/pull?limit=20", PULL)).json();
  assert.equal(first.items.length, 2);
  assert.equal(first.has_more, true);
  assert.ok(first.cursor);
  // A stale KV view still contains all of the first page's keys.
  const second = await (await request("GET", "/pull?cursor=" + encodeURIComponent(first.cursor), PULL)).json();
  assert.equal(second.items.length, 2);
  assert.equal(second.has_more, false);
  assert.equal(new Set([...first.items, ...second.items].map(({ id }) => id)).size, 4);
});

test("malformed requests, corrupt KV records and inbox errors are handled", async () => {
  const { request, values, env } = fixture();
  for (const body of ["[]", '"text"', "null"]) {
    assert.equal((await request("POST", "/push", PUSH, body)).status, 400);
  }
  assert.equal((await request("POST", "/push?format=wrong", PUSH, "{}")).status, 400);
  for (const limit of ["0", "-1", "1.5", "abc"]) {
    assert.equal((await request("GET", "/pull?limit=" + limit, PULL)).status, 400);
  }
  const id = "msg:1797552000000:00000000";
  for (const ids of [[], Array(51).fill(id)]) {
    assert.equal((await request("POST", "/ack", PULL, JSON.stringify({ ids }))).status, 400);
  }
  values.set(id, "{");
  assert.deepEqual((await (await request("GET", "/pull", PULL)).json()).items,
    [{ id, format: "auto", payload: null }]);
  assert.equal(values.size, 1);
  env.HEALTH_INBOX.list = async () => { throw Error("KV offline"); };
  const unavailable = await request("GET", "/pull", PULL);
  assert.equal(unavailable.status, 503);
  assert.deepEqual(await unavailable.json(), { ok: false, error: "inbox_unavailable" });
});

test("push and pull limits count UTF-8 bytes including the page envelope", async () => {
  const { request, values } = fixture();
  // Eleven JSON framing bytes and one ASCII byte make the UTF-8 payload exactly 2 MiB.
  const payload = JSON.stringify({ text: "😀".repeat((2 * 1024 * 1024 - 12) / 4) + "a" });
  assert.equal(Buffer.byteLength(payload), 2 * 1024 * 1024);
  assert.equal((await request("POST", "/push", PUSH, payload)).status, 201);
  assert.equal((await request("POST", "/push", PUSH, payload + " ")).status, 413);
  assert.equal((await request("POST", "/push", PUSH, payload)).status, 201);
  const first = await request("GET", "/pull", PULL);
  const raw = await first.text();
  assert.ok(Buffer.byteLength(raw) <= 4 * 1024 * 1024);
  const page = JSON.parse(raw);
  assert.equal(page.items.length, 1);
  assert.equal(page.has_more, true);
  const next = await request("GET", "/pull?cursor=" + encodeURIComponent(page.cursor), PULL);
  assert.equal((await next.json()).items.length, 1);
  assert.equal(values.size, 2);
});
