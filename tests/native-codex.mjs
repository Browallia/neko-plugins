#!/usr/bin/env node
import { createInterface } from "node:readline";

const args = process.argv.slice(2);
if (args[0] !== "app-server" || args.includes("--startup-oauth") || args.includes("--version")) {
  console.log(JSON.stringify(args));
} else {
  for await (const line of createInterface({ input: process.stdin })) {
    const { id, method, params } = JSON.parse(line);
    if (id == null) continue;
    const result = {
      "model/list": { data: [{ id: "native", model: "native", isDefault: true }], nextCursor: null },
      "thread/list": { data: ["main", "member", "waiting", "failed"].map(id => ({ id, updatedAt: 1 })), nextCursor: "next" },
      "config/read": {
        config: { model: "native" },
        layers: params?.includeLayers ? [{ name: { type: "user", file: "/test/config.toml" }, version: "rev-7" }] : [],
      },
      "thread/start": params?.modelProvider === "codex-copilot"
        ? { thread: { id: "copilot-thread", modelProvider: "codex-copilot", model: params.model }, model: params.model, modelProvider: "codex-copilot", params }
        : { thread: { id: "native-title" }, params },
      "thread/read": params?.threadId === "copilot-thread"
        ? { thread: { id: "copilot-thread", modelProvider: "codex-copilot", model: "gpt-1.0-fixture" }, params }
        : { method, params, args, token: process.env.NEKO_AGENT_TOKEN },
      "thread/resume": params?.threadId === "copilot-thread"
        ? { thread: { id: "copilot-thread", modelProvider: "codex-copilot", model: params.model ?? "gpt-1.0-fixture" }, model: params.model ?? "gpt-1.0-fixture", modelProvider: "codex-copilot", params }
        : { method, params, args, token: process.env.NEKO_AGENT_TOKEN },
    }[method] ?? { method, params, args, token: process.env.NEKO_AGENT_TOKEN };
    console.log(JSON.stringify({ id, result }));
  }
}
