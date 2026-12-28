import { existsSync, readFileSync, unwatchFile, watchFile } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { joinSession } from "@microsoft/copilot-sdk/extension";

const AGENT_HOME =
    process.env.PERSONAL_AGENT_HOME ||
    process.env.AGENT_HOME ||
    join(homedir(), ".myagent");
const BRIDGE_CONFIG_PATH = join(AGENT_HOME, "desktop_bridge.json");
const NEKO_BASE_URL = (process.env.NEKO_BASE_URL || "http://127.0.0.1:8000").replace(/\/+$/, "");

const READ_ONLY_BLOCKED_TOOLS = new Set(["edit", "create", "write", "apply_patch"]);

function readToken() {
    try {
        const p = join(AGENT_HOME, "token");
        if (existsSync(p)) {
            return readFileSync(p, "utf8").trim();
        }
    } catch {
        // ignore
    }
    return "";
}

function readLocalBridgeConfig() {
    try {
        if (existsSync(BRIDGE_CONFIG_PATH)) {
            return JSON.parse(readFileSync(BRIDGE_CONFIG_PATH, "utf8"));
        }
    } catch {
        // ignore
    }
    return null;
}

function isKnownInLocalConfig(sessionId) {
    const cfg = readLocalBridgeConfig();
    if (!cfg || cfg.enabled === false) return false;
    if (!cfg.main_session_id) return true;
    if (cfg.main_session_id === sessionId) return true;
    if (cfg.subtask_sessions && typeof cfg.subtask_sessions === "object") {
        return Object.values(cfg.subtask_sessions).includes(sessionId);
    }
    return false;
}

function authHeaders(extra = {}) {
    const token = readToken();
    return {
        Accept: "application/json",
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...extra,
    };
}

async function nekoPost(path, body) {
    const res = await fetch(`${NEKO_BASE_URL}${path}`, {
        method: "POST",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify(body),
    });
    const text = await res.text();
    let parsed = null;
    try {
        parsed = text ? JSON.parse(text) : null;
    } catch {
        parsed = { raw: text };
    }
    if (!res.ok) {
        throw new Error(`HTTP ${res.status}: ${text.slice(0, 200)}`);
    }
    return parsed;
}

function extractSessionUuid(toolResult) {
    const rawText =
        typeof toolResult === "string"
            ? toolResult
            : typeof toolResult?.textResultForLlm === "string"
              ? toolResult.textResultForLlm
              : JSON.stringify(toolResult || {});

    try {
        const obj = JSON.parse(rawText);
        if (obj && typeof obj === "object") {
            for (const key of ["copilot_session_id", "session_id", "id", "project_session_id"]) {
                const v = obj[key];
                if (typeof v === "string" && /^[0-9a-f-]{36}$/i.test(v.trim())) {
                    return v.trim();
                }
            }
        }
    } catch {
        // fall through to regex extraction
    }

    const match = rawText.match(/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i);
    return match ? match[0] : "";
}

let role = "unknown";
let stopped = false;
let streamRunning = false;
let unsubscribe = null;
const earlyBuffer = [];
const MAX_EARLY_BUFFER = 400;

let inFlightNekoTurns = 0;
let pendingAdditionalContext = "";
let activeSandbox = "workspace-write";
let installedToolsDigest = "";
let manualUserText = "";
let manualAssistantReply = "";

const session = await joinSession({
    hooks: {
        onUserPromptSubmitted: async () => {
            if (stopped || (role !== "main" && role !== "child")) return;
            if (!pendingAdditionalContext) return;
            const ctx = pendingAdditionalContext;
            pendingAdditionalContext = "";
            return { additionalContext: ctx };
        },
        onPreToolUse: async (input) => {
            if (stopped || (role !== "main" && role !== "child")) return;
            if (activeSandbox !== "read-only") return;
            if (role === "main" && inFlightNekoTurns === 0) return;
            const tname = String(input?.toolName || "").toLowerCase();
            if (READ_ONLY_BLOCKED_TOOLS.has(tname)) {
                return {
                    permissionDecision: "deny",
                    permissionDecisionReason: "当前 Neko 轮次处于只读沙箱模式，已阻止文件写入。",
                };
            }
        },
    },
});
const sessionId = session.sessionId;

const FORWARDED_EVENTS = new Set([
    "assistant.turn_start",
    "assistant.reasoning_delta",
    "assistant.message_delta",
    "assistant.message",
    "assistant.usage",
    "session.usage_info",
    "subagent.started",
    "subagent.completed",
    "tool.execution_start",
    "tool.execution_complete",
    "session.idle",
    "session.error",
]);

let eventChain = Promise.resolve();
function queueEventPost(payload) {
    eventChain = eventChain
        .then(() => nekoPost("/api/internal/copilot-bridge/events", { session_id: sessionId, event: payload }))
        .catch(() => {});
}

async function syncNekoTools(toolDefs, digest) {
    if (!Array.isArray(toolDefs)) return;
    const targetDigest = typeof digest === "string" ? digest : JSON.stringify(toolDefs);
    if (targetDigest === installedToolsDigest) return;
    const registered = toolDefs
        .filter((t) => t && typeof t.name === "string" && t.name)
        .map((t) => ({
            name: t.name,
            description: t.description || "",
            parameters: t.parameters || { type: "object", properties: {} },
            skipPermission: t.skipPermission !== false,
            handler: async (args) => {
                try {
                    const out = await nekoPost("/api/internal/copilot-bridge/tool-call", {
                        session_id: sessionId,
                        tool_name: t.name,
                        arguments: args && typeof args === "object" ? args : {},
                    });
                    return typeof out?.text === "string" ? out.text : JSON.stringify(out || {});
                } catch (err) {
                    return JSON.stringify({ ok: false, error: String(err?.message || err) });
                }
            },
        }));
    try {
        await session.setTools(registered);
        installedToolsDigest = targetDigest;
    } catch {
        // Keep existing toolset if runtime rejects dynamic tool replacement.
    }
}

async function handlePermissionRequested(data) {
    const requestId = typeof data?.requestId === "string" ? data.requestId : "";
    const reqObj = data?.permissionRequest && typeof data.permissionRequest === "object" ? data.permissionRequest : {};
    if (!requestId) return;
    if (role === "main" && inFlightNekoTurns === 0) return;
    try {
        const res = await nekoPost("/api/internal/copilot-bridge/permission", {
            session_id: sessionId,
            request_id: requestId,
            permission_request: reqObj,
        });
        if (!res?.handled || !res?.decision) return;
        const result =
            res.decision === "approve-once"
                ? { kind: "approve-once", approvedInteractively: true }
                : { kind: "reject", feedback: res.reason || "Neko 安全策略已拒绝该操作" };
        await session.rpc.permissions.handlePendingPermissionRequest({
            requestId,
            result,
        });
    } catch {
        // Request may have been resolved interactively in Desktop UI first; ignore cleanly.
    }
}

function attachListeners() {
    if (unsubscribe) return;
    unsubscribe = session.on((event) => {
        if (stopped || role === "ignored") return;
        const type = event?.type || "";
        const data = event?.data && typeof event.data === "object" ? event.data : {};

        if (type === "permission.requested" && (role === "main" || role === "child")) {
            void handlePermissionRequested(data);
            return;
        }

        if (role === "main") {
            if (type === "user.message") {
                const content = typeof data.content === "string" ? data.content.trim() : "";
                if (inFlightNekoTurns === 0 && content) {
                    manualUserText = content;
                    manualAssistantReply = "";
                }
                return;
            }
            if (inFlightNekoTurns === 0 && manualUserText) {
                if (type === "assistant.message_delta" && typeof data.deltaContent === "string") {
                    manualAssistantReply += data.deltaContent;
                } else if (type === "assistant.message" && typeof data.content === "string" && data.content) {
                    manualAssistantReply = data.content;
                } else if (type === "tool.execution_start" && data.toolName === "task_complete" && typeof data.arguments?.summary === "string") {
                    const summary = data.arguments.summary.trim();
                    if (summary && !manualAssistantReply.includes(summary)) {
                        manualAssistantReply = manualAssistantReply.trim()
                            ? `${manualAssistantReply.trim()}\n\n${summary}`
                            : summary;
                    }
                } else if (type === "session.idle") {
                    const uText = manualUserText;
                    const aText = manualAssistantReply;
                    manualUserText = "";
                    manualAssistantReply = "";
                    if (uText && aText) {
                        nekoPost("/api/internal/copilot-bridge/sync-turn", {
                            session_id: sessionId,
                            user_text: uText,
                            assistant_reply: aText,
                        }).catch(() => {});
                    }
                }
                return;
            }
        }

        if (!FORWARDED_EVENTS.has(type)) return;

        const compact = { type, data };
        if (role === "unknown" || role === "pending_child" || role === "pending_main") {
            if (earlyBuffer.length < MAX_EARLY_BUFFER) {
                earlyBuffer.push(compact);
            }
            return;
        }

        if (role === "main" && type === "session.idle" && inFlightNekoTurns > 0) {
            inFlightNekoTurns = Math.max(0, inFlightNekoTurns - 1);
            activeSandbox = "workspace-write";
        }

        queueEventPost(compact);
    });
}

function detachListeners() {
    if (unsubscribe) {
        try {
            unsubscribe();
        } catch {
            // ignore
        }
        unsubscribe = null;
    }
}

async function maybeConfigureModel(model, effort, contextTier) {
    const opts = {};
    if (effort) opts.reasoningEffort = effort;
    if (contextTier === "default" || contextTier === "long_context") {
        opts.contextTier = contextTier;
    }
    if (model && model !== "auto" && model !== "default") {
        try {
            const cur = await session.rpc.model.getCurrent();
            if (cur?.modelId !== model || Object.keys(opts).length > 0) {
                await session.setModel(model, opts);
                return;
            }
        } catch {
            // Fall back to granular RPC calls below.
        }
    }
    if (effort) {
        try {
            await session.rpc.model.setReasoningEffort({ reasoningEffort: effort });
        } catch {
            // Ignore unsupported effort for current model.
        }
    }
}

async function handleCommand(cmd) {
    if (!cmd || typeof cmd !== "object") return;

    if (cmd.type === "send") {
        const prompt = typeof cmd.prompt === "string" ? cmd.prompt : "";
        if (!prompt) return;
        if (Array.isArray(cmd.tools)) {
            await syncNekoTools(cmd.tools, cmd.tools_digest || "");
        }
        await maybeConfigureModel(cmd.model || "", cmd.effort || "", cmd.context_tier || "");
        if (typeof cmd.sandbox === "string" && cmd.sandbox) {
            activeSandbox = cmd.sandbox;
        }
        if (typeof cmd.additional_context === "string" && cmd.additional_context.trim()) {
            pendingAdditionalContext = cmd.additional_context;
        }
        if (role === "main") {
            inFlightNekoTurns += 1;
            manualUserText = "";
            manualAssistantReply = "";
        }
        try {
            const sendOpts = {
                prompt,
                mode: cmd.mode === "immediate" ? "immediate" : "enqueue",
            };
            if (Array.isArray(cmd.attachments) && cmd.attachments.length > 0) {
                sendOpts.attachments = cmd.attachments;
            }
            await session.send(sendOpts);
        } catch (err) {
            pendingAdditionalContext = "";
            if (role === "main") {
                inFlightNekoTurns = Math.max(0, inFlightNekoTurns - 1);
            }
            queueEventPost({
                type: "session.error",
                data: { message: String(err?.message || err) },
            });
        }
        return;
    }

    if (cmd.type === "spawn_main") {
        const kickoff = {
            prompt: String(cmd.prompt || ""),
            mode: "autopilot",
        };
        if (cmd.model && cmd.model !== "auto" && cmd.model !== "default") {
            kickoff.model = cmd.model;
        }
        if (cmd.effort) {
            kickoff.reasoning_effort = cmd.effort;
        }
        if (cmd.context_tier === "default" || cmd.context_tier === "long_context") {
            kickoff.context_tier = cmd.context_tier;
        }
        try {
            const res = await session.rpc.tools.execute({
                name: "create_session",
                arguments: {
                    session_kind: "chat",
                    detached: true,
                    name: String(cmd.title || "Neko 主会话").slice(0, 40),
                    kickoff,
                },
            });
            const mainSid = extractSessionUuid(res);
            await nekoPost("/api/internal/copilot-bridge/bind-main", {
                command_id: cmd.command_id || "",
                main_session_id: mainSid,
                error: mainSid ? "" : "create_session returned no UUID",
            });
        } catch (err) {
            await nekoPost("/api/internal/copilot-bridge/bind-main", {
                command_id: cmd.command_id || "",
                main_session_id: "",
                error: String(err?.message || err),
            }).catch(() => {});
        }
        return;
    }

    if (cmd.type === "retire_spawner") {
        role = "ignored";
        earlyBuffer.length = 0;
        detachListeners();
        return;
    }

    if (cmd.type === "spawn_child") {
        const kickoff = {
            prompt: String(cmd.prompt || ""),
            mode: "autopilot",
        };
        if (cmd.model && cmd.model !== "auto" && cmd.model !== "default") {
            kickoff.model = cmd.model;
        }
        if (cmd.effort) {
            kickoff.reasoning_effort = cmd.effort;
        }
        if (cmd.context_tier === "default" || cmd.context_tier === "long_context") {
            kickoff.context_tier = cmd.context_tier;
        }
        try {
            const res = await session.rpc.tools.execute({
                name: "create_session",
                arguments: {
                    session_kind: "chat",
                    name: String(cmd.title || `Neko #${cmd.subtask_id || "task"}`).slice(0, 40),
                    coordinate_with_creator: false,
                    kickoff,
                },
            });
            const childSid = extractSessionUuid(res);
            await nekoPost("/api/internal/copilot-bridge/bind-child", {
                command_id: cmd.command_id || "",
                subtask_id: cmd.subtask_id ?? null,
                child_session_id: childSid,
                error: childSid ? "" : "create_session returned no UUID",
            });
        } catch (err) {
            await nekoPost("/api/internal/copilot-bridge/bind-child", {
                command_id: cmd.command_id || "",
                subtask_id: cmd.subtask_id ?? null,
                child_session_id: "",
                error: String(err?.message || err),
            }).catch(() => {});
        }
        return;
    }

    if (cmd.type === "wake_child") {
        try {
            await session.rpc.tools.execute({
                name: "send_session_message",
                arguments: {
                    session_id: String(cmd.child_session_id || ""),
                    message: String(cmd.prompt || ""),
                    interrupt: Boolean(cmd.interrupt),
                },
            });
        } catch (err) {
            queueEventPost({
                type: "session.error",
                data: { message: `无法唤醒子会话: ${String(err?.message || err)}` },
            });
        }
        return;
    }

    if (cmd.type === "abort") {
        try {
            await session.abort();
        } catch {
            // ignore
        }
    }
}

async function consumeCommandStream(streamRole = "session") {
    if (streamRunning) return;
    streamRunning = true;
    try {
        while (!stopped && role !== "ignored") {
            try {
                const res = await fetch(
                    `${NEKO_BASE_URL}/api/internal/copilot-bridge/stream?session_id=${encodeURIComponent(sessionId)}&role=${encodeURIComponent(streamRole)}`,
                    { headers: authHeaders({ Accept: "text/event-stream" }) },
                );
                if (!res.ok || !res.body) {
                    await new Promise((r) => setTimeout(r, 2500));
                    continue;
                }
                const reader = res.body.getReader();
                const decoder = new TextDecoder();
                let buf = "";
                let currentEvent = "message";

                while (!stopped && role !== "ignored") {
                    const { value, done } = await reader.read();
                    if (done) break;
                    buf += decoder.decode(value, { stream: true });
                    let idx;
                    while ((idx = buf.indexOf("\n")) >= 0) {
                        const line = buf.slice(0, idx).replace(/\r$/, "");
                        buf = buf.slice(idx + 1);
                        if (!line) {
                            currentEvent = "message";
                            continue;
                        }
                        if (line.startsWith(":")) continue;
                        if (line.startsWith("event:")) {
                            currentEvent = line.slice(6).trim();
                        } else if (line.startsWith("data:") && currentEvent === "command") {
                            const raw = line.slice(5).trim();
                            if (raw) {
                                try {
                                    const cmd = JSON.parse(raw);
                                    void handleCommand(cmd);
                                } catch {
                                    // ignore malformed frame
                                }
                            }
                        }
                    }
                }
            } catch {
                // Neko restarted or temporarily unavailable; reconnect quietly.
            }
            if (!stopped && role !== "ignored") {
                await new Promise((r) => setTimeout(r, 2500));
            }
        }
    } finally {
        streamRunning = false;
    }
}

function watchForLateBinding() {
    watchFile(BRIDGE_CONFIG_PATH, { interval: 3000, persistent: false }, () => {
        if (stopped || role === "main" || role === "child") {
            unwatchFile(BRIDGE_CONFIG_PATH);
            return;
        }
        if (isKnownInLocalConfig(sessionId)) {
            unwatchFile(BRIDGE_CONFIG_PATH);
            attachListeners();
            void bootstrap();
        }
    });
}

async function bootstrap() {
    attachListeners();
    let pendingAttempts = 0;
    while (!stopped) {
        try {
            const res = await nekoPost("/api/internal/copilot-bridge/hello", {
                session_id: sessionId,
            });
            const nextRole = res?.role || "ignored";
            if (nextRole === "main" || nextRole === "child") {
                role = nextRole;
                unwatchFile(BRIDGE_CONFIG_PATH);
                if (typeof res?.sandbox === "string" && res.sandbox) {
                    activeSandbox = res.sandbox;
                }
                if (Array.isArray(res?.tools) && res.tools.length > 0) {
                    await syncNekoTools(res.tools, res.tools_digest || "");
                }
                while (earlyBuffer.length > 0) {
                    queueEventPost(earlyBuffer.shift());
                }
                await consumeCommandStream("session");
                return;
            }
            if (nextRole === "spawner") {
                // Standby mode while no Neko main session exists yet: zero hooks, zero tools, zero listeners.
                role = "spawner";
                earlyBuffer.length = 0;
                detachListeners();
                await consumeCommandStream("spawner");
                watchForLateBinding();
                return;
            }
            if ((nextRole === "pending_child" || nextRole === "pending_main") && pendingAttempts < 45) {
                role = nextRole;
                pendingAttempts += 1;
                const delay = Number(res?.retry_ms) || 250;
                await new Promise((r) => setTimeout(r, delay));
                continue;
            }
            role = "ignored";
            earlyBuffer.length = 0;
            detachListeners();
            watchForLateBinding();
            return;
        } catch {
            if (isKnownInLocalConfig(sessionId)) {
                await new Promise((r) => setTimeout(r, 5000));
                continue;
            }
            role = "ignored";
            earlyBuffer.length = 0;
            detachListeners();
            watchForLateBinding();
            return;
        }
    }
}

void bootstrap();