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

const session = await joinSession();
const sessionId = session.sessionId;

let role = "unknown";
let stopped = false;
let streamRunning = false;
let unsubscribe = null;
const earlyBuffer = [];
const MAX_EARLY_BUFFER = 400;

let inFlightNekoTurns = 0;
let manualUserText = "";
let manualAssistantReply = "";

const FORWARDED_EVENTS = new Set([
    "assistant.turn_start",
    "assistant.message_delta",
    "assistant.message",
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

function attachListeners() {
    if (unsubscribe) return;
    unsubscribe = session.on((event) => {
        if (stopped || role === "ignored") return;
        const type = event?.type || "";
        const data = event?.data && typeof event.data === "object" ? event.data : {};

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
        if (role === "unknown" || role === "pending_child") {
            if (earlyBuffer.length < MAX_EARLY_BUFFER) {
                earlyBuffer.push(compact);
            }
            return;
        }

        if (role === "main" && type === "session.idle" && inFlightNekoTurns > 0) {
            inFlightNekoTurns = Math.max(0, inFlightNekoTurns - 1);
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

async function maybeSwitchModelAndEffort(model, effort) {
    if (model && model !== "auto" && model !== "default") {
        try {
            const cur = await session.rpc.model.getCurrent();
            if (cur?.modelId !== model) {
                await session.rpc.model.switchTo({ modelId: model });
            }
        } catch {
            // Keep current desktop model if requested model ID isn't switchable.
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
        await maybeSwitchModelAndEffort(cmd.model || "", cmd.effort || "");
        if (role === "main") {
            inFlightNekoTurns += 1;
            manualUserText = "";
            manualAssistantReply = "";
        }
        try {
            await session.send({
                prompt,
                mode: cmd.mode === "immediate" ? "immediate" : "enqueue",
            });
        } catch (err) {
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

async function consumeCommandStream() {
    if (streamRunning) return;
    streamRunning = true;
    try {
        while (!stopped) {
            try {
                const res = await fetch(
                    `${NEKO_BASE_URL}/api/internal/copilot-bridge/stream?session_id=${encodeURIComponent(sessionId)}`,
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

                while (!stopped) {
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
            if (!stopped) {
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
                while (earlyBuffer.length > 0) {
                    queueEventPost(earlyBuffer.shift());
                }
                await consumeCommandStream();
                return;
            }
            if (nextRole === "pending_child" && pendingAttempts < 45) {
                role = "pending_child";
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