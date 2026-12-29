// Both stdio transports use only explicit configuration or the host's runtime record.
import { closeSync, constants, fstatSync, openSync, readSync } from "node:fs";
import path from "node:path";

export const local = url => ["http:", "https:"].includes(url.protocol) &&
  ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname) && url.port !== "0" &&
  !url.username && !url.password && !url.search && !url.hash;

function runtimeOrigin(env) {
  const home = env.PERSONAL_AGENT_HOME?.trim() || env.AGENT_HOME?.trim();
  if (!home || !path.isAbsolute(home)) return null;
  let fd;
  try {
    const file = path.join(home, "runtime", "server.json");
    fd = openSync(file, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    const st = fstatSync(fd);
    const limit = 16384;
    if (!st.isFile() || st.size > limit ||
        (typeof process.getuid === "function" && st.uid !== process.getuid())) return null;
    const bytes = Buffer.alloc(limit + 1);
    let size = 0;
    while (size < bytes.length) {
      const count = readSync(fd, bytes, size, bytes.length - size, null);
      if (!count) break;
      size += count;
    }
    if (size > limit) return null;
    const { host, port } = JSON.parse(bytes.toString("utf8", 0, size));
    if (!Number.isInteger(port) || port < 1 || port > 65535) return null;
    // A wildcard bind is reachable through the matching loopback family.
    if (["::", "::1", "[::1]"].includes(host)) return `http://[::1]:${port}`;
    if (host === "localhost") return `http://localhost:${port}`;
    if (!host || host === "0.0.0.0" || host === "127.0.0.1") return `http://127.0.0.1:${port}`;
  } catch { /* The host may be offline. */ }
  finally { if (fd !== undefined) closeSync(fd); }
  return null;
}

export function resolveLocalNekoEndpoint(env = process.env) {
  const origin = env.NEKO_AGENT_URL?.trim() || runtimeOrigin(env);
  if (!origin) return null;
  try {
    const base = new URL(origin);
    if (!local(base) || base.pathname !== "/") return null;
    const token = (env.NEKO_AGENT_TOKEN || env.PERSONAL_AGENT_TOKEN || env.AGENT_TOKEN || "").trim();
    return { base, token };
  } catch { return null; }
}
