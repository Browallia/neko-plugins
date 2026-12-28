// Official Copilot Desktop Canvas extension: Neko 会话同步
// Zero-coupling sync with local Neko (127.0.0.1:8000) via HTTP + SSE.
// NOTE: stdout is reserved for JSON-RPC — never call console.log.

import { createServer } from "node:http";
import { cpSync, existsSync, mkdirSync, readFileSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { join, resolve } from "node:path";
import { CanvasError, createCanvas, joinSession } from "@microsoft/copilot-sdk/extension";
import manifest from "./extension.json" with { type: "json" };
import { renderPanelHtml } from "./ui.mjs";

const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "::1", "[::1]"]);
const SESSION_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{6,127}$/;

const instances = new Map(); // instanceId -> { server, url, config, sseClients, upstreamAbort }

function normalizeLoopbackUrl(raw) {
    const candidate = (raw || process.env.NEKO_URL || "http://127.0.0.1:8000").trim().replace(/\/+$/, "");
    let parsed;
    try {
        parsed = new URL(candidate);
    } catch {
        throw new CanvasError("invalid_neko_url", "nekoUrl must be a valid loopback HTTP URL");
    }
    if (parsed.protocol !== "http:" || !LOOPBACK_HOSTS.has(parsed.hostname)) {
        throw new CanvasError("invalid_neko_url", "nekoUrl must point to localhost / 127.0.0.1");
    }
    return parsed.origin;
}

function resolveAgentHome(override) {
    const raw = (override || process.env.PERSONAL_AGENT_HOME || process.env.AGENT_HOME || join(homedir(), ".myagent")).trim();
    return resolve(raw);
}

function readNekoToken(agentHome) {
    const explicit = (process.env.PERSONAL_AGENT_TOKEN || process.env.AGENT_TOKEN || "").trim();
    if (explicit) return explicit;
    try {
        const tokenPath = join(agentHome, "token");
        if (existsSync(tokenPath) && statSync(tokenPath).isFile()) {
            return readFileSync(tokenPath, "utf8").trim();
        }
    } catch {
        // Auto-token loopback bypass works without token when NEKO_LOCAL_NO_AUTH is unset.
    }
    return "";
}

async function nekoFetch(cfg, path, options = {}) {
    const token = readNekoToken(cfg.agentHome);
    const headers = { ...(options.headers || {}) };
    if (token) headers.Authorization = `Bearer ${token}`;
    if (options.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
    const resp = await fetch(`${cfg.nekoUrl}${path}`, {
        method: options.method || "GET",
        headers,
        body: options.body ? JSON.stringify(options.body) : undefined,
        signal: AbortSignal.timeout(8000),
    });
    const text = await resp.text();
    let parsed = {};
    try {
        parsed = text ? JSON.parse(text) : {};
    } catch {
        parsed = { raw: text };
    }
    if (!resp.ok) {
        const detail = parsed?.detail || parsed?.error || `HTTP ${resp.status}`;
        throw new CanvasError("neko_api_error", String(detail));
    }
    return parsed;
}

async function fetchSnapshot(cfg) {
    try {
        const [health, subRes, msgRes, appRes] = await Promise.all([
            nekoFetch(cfg, "/api/health"),
            nekoFetch(cfg, "/api/subtasks?limit=30").catch(() => ({ items: [] })),
            nekoFetch(cfg, "/api/messages?limit=20").catch(() => []),
            nekoFetch(cfg, "/api/approvals?status=pending&limit=30").catch(() => ({ items: [] })),
        ]);
        const messages = Array.isArray(msgRes) ? msgRes : (msgRes.items || msgRes.messages || []);
        return {
            online: health?.status === "ok",
            health,
            subtasks: Array.isArray(subRes.items) ? subRes.items : [],
            messages,
            approvals: Array.isArray(appRes.items) ? appRes.items : [],
            error: "",
        };
    } catch (err) {
        return {
            online: false,
            health: null,
            subtasks: [],
            messages: [],
            approvals: [],
            error: err instanceof Error ? err.message : "无法连接到本地 Neko 服务",
        };
    }
}

function exportIsolatedSession(cfg, sessionId) {
    if (!SESSION_ID_RE.test(sessionId)) {
        throw new CanvasError("invalid_session_id", "Invalid Copilot session ID format");
    }
    const srcRoot = resolve(join(cfg.agentHome, "native", "copilot", "session-state"));
    const srcDir = resolve(join(srcRoot, sessionId));
    if (!srcDir.startsWith(srcRoot) || !existsSync(srcDir)) {
        throw new CanvasError("session_not_found", `Isolated session ${sessionId} not found in ${srcRoot}`);
    }
    const destRoot = resolve(join(homedir(), ".copilot", "session-state"));
    const destDir = resolve(join(destRoot, sessionId));
    mkdirSync(destRoot, { recursive: true });
    cpSync(srcDir, destDir, { recursive: true, force: false, errorOnExist: false });
    return {
        ok: true,
        sessionId,
        exportedPath: destDir,
        resumeCommand: `copilot --resume=${sessionId}`,
    };
}

function startUpstreamSseRelay(entry) {
    const controller = new AbortController();
    entry.upstreamAbort = controller;

    async function loop() {
        while (!controller.signal.aborted) {
            try {
                const token = readNekoToken(entry.config.agentHome);
                const headers = { Accept: "text/event-stream" };
                if (token) headers.Authorization = `Bearer ${token}`;
                const resp = await fetch(`${entry.config.nekoUrl}/api/events`, {
                    headers,
                    signal: controller.signal,
                });
                if (!resp.ok || !resp.body) throw new Error(`SSE HTTP ${resp.status}`);
                const reader = resp.body.getReader();
                const decoder = new TextDecoder();
                let buf = "";
                while (!controller.signal.aborted) {
                    const { value, done } = await reader.read();
                    if (done) break;
                    buf += decoder.decode(value, { stream: true });
                    if (buf.includes("\n\n")) {
                        const chunks = buf.split("\n\n");
                        buf = chunks.pop() || "";
                        for (const _chunk of chunks) {
                            for (const client of entry.sseClients) {
                                try {
                                    client.write("event: neko_update\ndata: {}\n\n");
                                } catch {
                                    entry.sseClients.delete(client);
                                }
                            }
                        }
                    }
                }
            } catch {
                // Back off gently while Neko is offline or restarting.
            }
            if (!controller.signal.aborted) {
                await new Promise((r) => setTimeout(r, 2500));
            }
        }
    }
    void loop();
}

async function readJsonBody(req) {
    const chunks = [];
    let size = 0;
    for await (const chunk of req) {
        size += chunk.length;
        if (size > 65536) throw new CanvasError("payload_too_large", "Request body exceeds 64 KiB");
        chunks.push(chunk);
    }
    const text = Buffer.concat(chunks).toString("utf8");
    return text ? JSON.parse(text) : {};
}

async function startPanelServer(cfg) {
    const sseClients = new Set();
    const entry = { server: null, url: "", config: cfg, sseClients, upstreamAbort: null };

    const server = createServer(async (req, res) => {
        try {
            const url = new URL(req.url || "/", "http://127.0.0.1");
            if (req.method === "GET" && url.pathname === "/") {
                res.setHeader("Content-Type", "text/html; charset=utf-8");
                res.end(renderPanelHtml({ initialTab: cfg.tab, nekoUrl: cfg.nekoUrl }));
                return;
            }
            if (req.method === "GET" && url.pathname === "/events") {
                res.writeHead(200, {
                    "Content-Type": "text/event-stream; charset=utf-8",
                    "Cache-Control": "no-cache",
                    Connection: "keep-alive",
                });
                res.write(": connected\n\n");
                sseClients.add(res);
                req.on("close", () => sseClients.delete(res));
                return;
            }
            if (req.method === "GET" && url.pathname === "/api/snapshot") {
                const snap = await fetchSnapshot(entry.config);
                res.setHeader("Content-Type", "application/json; charset=utf-8");
                res.end(JSON.stringify(snap));
                return;
            }
            if (req.method === "POST" && url.pathname === "/api/subtask-message") {
                const body = await readJsonBody(req);
                const out = await nekoFetch(entry.config, `/api/subtasks/${Number(body.subtaskId)}/messages`, {
                    method: "POST",
                    body: { content: String(body.content || ""), mode: body.mode === "steer" ? "steer" : "queue" },
                });
                res.setHeader("Content-Type", "application/json; charset=utf-8");
                res.end(JSON.stringify(out));
                return;
            }
            if (req.method === "POST" && url.pathname === "/api/resolve-approval") {
                const body = await readJsonBody(req);
                const out = await nekoFetch(entry.config, `/api/approvals/${encodeURIComponent(String(body.approvalId))}/resolve`, {
                    method: "POST",
                    body: { decision: String(body.decision || "deny"), reason: String(body.reason || "") },
                });
                res.setHeader("Content-Type", "application/json; charset=utf-8");
                res.end(JSON.stringify(out));
                return;
            }
            if (req.method === "POST" && url.pathname === "/api/export-session") {
                const body = await readJsonBody(req);
                const out = exportIsolatedSession(entry.config, String(body.sessionId || ""));
                res.setHeader("Content-Type", "application/json; charset=utf-8");
                res.end(JSON.stringify(out));
                return;
            }
            if (req.method === "POST" && url.pathname === "/api/chat-send") {
                const body = await readJsonBody(req);
                const out = await nekoFetch(entry.config, "/api/chat/send", {
                    method: "POST",
                    body: { text: String(body.text || "") },
                });
                res.setHeader("Content-Type", "application/json; charset=utf-8");
                res.end(JSON.stringify(out));
                return;
            }
            res.statusCode = 404;
            res.end(JSON.stringify({ error: "Not found" }));
        } catch (err) {
            res.statusCode = 400;
            res.setHeader("Content-Type", "application/json; charset=utf-8");
            res.end(JSON.stringify({ error: err instanceof Error ? err.message : "Request failed" }));
        }
    });

    await new Promise((resolveListen) => server.listen(0, "127.0.0.1", resolveListen));
    const addr = server.address();
    const port = typeof addr === "object" && addr ? addr.port : 0;
    entry.server = server;
    entry.url = `http://127.0.0.1:${port}/`;
    startUpstreamSseRelay(entry);
    return entry;
}

function requireEntry(instanceId) {
    const entry = instances.get(instanceId);
    if (!entry) {
        throw new CanvasError("instance_not_found", `Canvas instance ${instanceId} is not open`);
    }
    return entry;
}

const [declaration] = manifest.canvases;

const actionHandlers = {
    refresh: async (ctx) => {
        const entry = requireEntry(ctx.instanceId);
        return await fetchSnapshot(entry.config);
    },
    send_subtask_message: async (ctx) => {
        const entry = requireEntry(ctx.instanceId);
        const { subtaskId, content, mode } = ctx.input || {};
        return await nekoFetch(entry.config, `/api/subtasks/${Number(subtaskId)}/messages`, {
            method: "POST",
            body: { content: String(content), mode: mode === "steer" ? "steer" : "queue" },
        });
    },
    resolve_approval: async (ctx) => {
        const entry = requireEntry(ctx.instanceId);
        const { approvalId, decision, reason } = ctx.input || {};
        return await nekoFetch(entry.config, `/api/approvals/${encodeURIComponent(String(approvalId))}/resolve`, {
            method: "POST",
            body: { decision: String(decision), reason: String(reason || "") },
        });
    },
    export_session: async (ctx) => {
        const entry = requireEntry(ctx.instanceId);
        return exportIsolatedSession(entry.config, String((ctx.input || {}).sessionId || ""));
    },
};

await joinSession({
    canvases: {
        definitions: [
            createCanvas({
                ...declaration,
                actions: declaration.actions?.map((action) => ({
                    ...action,
                    handler: actionHandlers[action.name],
                })),
                open: async (ctx) => {
                    const input = ctx.input || {};
                    const cfg = {
                        nekoUrl: normalizeLoopbackUrl(input.nekoUrl),
                        agentHome: resolveAgentHome(input.agentHome),
                        tab: input.tab || "subtasks",
                    };
                    let entry = instances.get(ctx.instanceId);
                    if (!entry) {
                        entry = await startPanelServer(cfg);
                        instances.set(ctx.instanceId, entry);
                    } else {
                        entry.config = cfg;
                    }
                    return {
                        title: declaration.displayName,
                        url: entry.url,
                    };
                },
                onClose: async (ctx) => {
                    const entry = instances.get(ctx.instanceId);
                    if (entry) {
                        instances.delete(ctx.instanceId);
                        entry.upstreamAbort?.abort();
                        for (const client of entry.sseClients) {
                            try { client.end(); } catch { /* ignore */ }
                        }
                        entry.sseClients.clear();
                        await new Promise((done) => entry.server.close(() => done()));
                    }
                },
            }),
        ],
    },
});

