/**
 * Renderer for the official GitHub Copilot Desktop Canvas: Neko 会话同步.
 * Uses only documented Canvas theme tokens so light/dark app themes stay native.
 */

export function renderPanelHtml({ initialTab = "subtasks", nekoUrl = "http://127.0.0.1:8000" }) {
    const safeUrl = escapeHtml(nekoUrl);
    const safeTab = ["subtasks", "chat", "approvals"].includes(initialTab) ? initialTab : "subtasks";
    return `<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Neko 会话同步</title>
  <style>
    :root {
      --status-bar-color: var(--background-color-default, #ffffff);
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--background-color-default, #ffffff);
      color: var(--text-color-default, #1f2328);
      font-family: var(--font-sans, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif);
      font-size: var(--text-body-medium, 14px);
      line-height: var(--leading-body-medium, 20px);
    }
    .shell { display: flex; flex-direction: column; min-height: 100vh; }
    header {
      position: sticky; top: 0; z-index: 10;
      background: var(--background-color-default, #ffffff);
      border-bottom: 1px solid var(--border-color-default, #d0d7de);
      padding: 12px 14px 10px;
      display: flex; flex-direction: column; gap: 8px;
    }
    .top-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
    .brand { display: flex; align-items: center; gap: 8px; font-weight: var(--font-weight-semibold, 600); font-size: 15px; }
    .pill {
      display: inline-flex; align-items: center; gap: 5px;
      font-size: 12px; padding: 2px 8px; border-radius: 999px;
      border: 1px solid var(--border-color-default, #d0d7de);
      color: var(--text-color-muted, #656d76);
    }
    .pill.ok { border-color: var(--true-color-blue, #0969da); color: var(--true-color-blue, #0969da); }
    .pill.err { border-color: var(--true-color-red, #cf222e); color: var(--true-color-red, #cf222e); }
    .tabs { display: flex; gap: 6px; }
    button {
      font-family: inherit; font-size: 12.5px; cursor: pointer;
      border: 1px solid var(--border-color-default, #d0d7de);
      background: transparent; color: var(--text-color-default, #1f2328);
      border-radius: 7px; padding: 5px 10px;
    }
    button:hover { border-color: var(--true-color-blue, #0969da); }
    button.active {
      background: var(--true-color-blue-muted, rgba(9,105,218,0.12));
      border-color: var(--true-color-blue, #0969da);
      color: var(--true-color-blue, #0969da);
      font-weight: var(--font-weight-semibold, 600);
    }
    button.primary {
      background: var(--true-color-blue, #0969da);
      border-color: var(--true-color-blue, #0969da);
      color: var(--color-white, #ffffff);
      font-weight: var(--font-weight-semibold, 600);
    }
    button.danger {
      border-color: var(--true-color-red, #cf222e);
      color: var(--true-color-red, #cf222e);
    }
    main { padding: 12px 14px 28px; display: flex; flex-direction: column; gap: 10px; }
    .card {
      border: 1px solid var(--border-color-default, #d0d7de);
      border-radius: 10px; padding: 11px 12px;
      display: flex; flex-direction: column; gap: 7px;
    }
    .row { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
    .muted { color: var(--text-color-muted, #656d76); font-size: 12px; }
    .mono, code {
      font-family: var(--font-mono, "SFMono-Regular", Consolas, monospace);
      font-size: var(--text-code-inline, 12px);
    }
    pre {
      margin: 0; padding: 8px 10px; border-radius: 7px;
      border: 1px solid var(--border-color-default, #d0d7de);
      overflow-x: auto; white-space: pre-wrap; word-break: break-word;
      max-height: 220px; overflow-y: auto;
      font-family: var(--font-mono, Consolas, monospace); font-size: 12px;
    }
    .controls { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; }
    input[type="text"], textarea {
      flex: 1; min-width: 160px; font-family: inherit; font-size: 13px;
      color: var(--text-color-default, #1f2328);
      background: var(--background-color-default, #ffffff);
      border: 1px solid var(--border-color-default, #d0d7de);
      border-radius: 7px; padding: 6px 9px;
    }
    .toast {
      position: fixed; bottom: 12px; right: 12px; left: 12px; max-width: 420px; margin: 0 auto;
      padding: 8px 12px; border-radius: 8px; font-size: 12.5px; display: none;
      background: var(--true-color-blue, #0969da); color: var(--color-white, #ffffff);
    }
    .toast.err { background: var(--true-color-red, #cf222e); }
    .toast.show { display: block; }
  </style>
</head>
<body>
  <div class="shell">
    <header>
      <div class="top-row">
        <div class="brand">Neko 会话同步 <span id="statusPill" class="pill">连接中…</span></div>
        <div class="controls">
          <span class="muted mono">${safeUrl}</span>
          <button id="refreshBtn" type="button">刷新</button>
        </div>
      </div>
      <div class="tabs">
        <button data-tab="subtasks" type="button">子任务 (<span id="countSubtasks">0</span>)</button>
        <button data-tab="chat" type="button">主会话 (<span id="countChat">0</span>)</button>
        <button data-tab="approvals" type="button">安全审批 (<span id="countApprovals">0</span>)</button>
      </div>
    </header>
    <main id="content"></main>
  </div>
  <div id="toast" class="toast"></div>

  <script>
    let activeTab = ${JSON.stringify(safeTab)};
    let state = { online: false, health: null, subtasks: [], messages: [], approvals: [], error: "" };

    function esc(s) {
      return String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
    }

    function showToast(msg, isErr = false) {
      const el = document.getElementById("toast");
      el.textContent = msg;
      el.className = "toast show" + (isErr ? " err" : "");
      clearTimeout(el._t);
      el._t = setTimeout(() => { el.className = "toast"; }, 3200);
    }

    async function api(path, body) {
      const res = await fetch(path, body ? {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      } : undefined);
      const data = await res.json();
      if (!res.ok || data.error) throw new Error(data.error || ("HTTP " + res.status));
      return data;
    }

    function render() {
      const pill = document.getElementById("statusPill");
      pill.textContent = state.online
        ? ("在线 · v" + (state.health?.version || "?") + (state.health?.active_subtasks ? (" · " + state.health.active_subtasks + " 运行中") : ""))
        : "未连接到 Neko";
      pill.className = "pill " + (state.online ? "ok" : "err");

      document.getElementById("countSubtasks").textContent = String(state.subtasks.length);
      document.getElementById("countChat").textContent = String(state.messages.length);
      document.getElementById("countApprovals").textContent = String(state.approvals.length);

      document.querySelectorAll(".tabs button").forEach((b) => {
        b.classList.toggle("active", b.dataset.tab === activeTab);
      });

      const root = document.getElementById("content");
      if (!state.online) {
        root.innerHTML = '<div class="card"><b>未检测到本地 Neko 服务</b><div class="muted">' + esc(state.error || "请先启动本地 Neko 服务（默认 http://127.0.0.1:8000），面板将自动重连。") + '</div></div>';
        return;
      }

      if (activeTab === "approvals") {
        if (!state.approvals.length) {
          root.innerHTML = '<div class="card"><div class="muted">当前没有待处理的安全审批请求。</div></div>';
          return;
        }
        root.innerHTML = state.approvals.map((a) => \`
          <div class="card">
            <div class="row">
              <b>\${esc(a.tool_name || a.summary || a.id)}</b>
              <span class="pill err">\${esc(a.level || "L2")} · \${esc(a.status || "pending")}</span>
            </div>
            <div class="muted">\${esc(a.summary || a.command || "")}</div>
            \${a.preview ? '<pre>' + esc(a.preview) + '</pre>' : ''}
            <div class="controls">
              <button class="primary" data-approve="\${esc(a.id)}" data-decision="once">批准本次</button>
              <button data-approve="\${esc(a.id)}" data-decision="session">本会话批准</button>
              <button class="danger" data-approve="\${esc(a.id)}" data-decision="deny">拒绝</button>
            </div>
          </div>
        \`).join("");
        return;
      }

      if (activeTab === "chat") {
        const composer = \`
          <div class="card">
            <div class="controls">
              <input id="chatInput" type="text" placeholder="向 Neko 主会话发送消息…" />
              <button id="chatSendBtn" class="primary" type="button">发送</button>
            </div>
          </div>
        \`;
        const items = state.messages.slice(-15).reverse().map((m) => \`
          <div class="card">
            <div class="row">
              <b>#\${esc(m.id)} · \${esc(m.domain || "主会话")}</b>
              <span class="muted">\${esc(m.created_at || "")}</span>
            </div>
            <div><b>用户：</b>\${esc(m.content || "")}</div>
            \${m.reply ? '<pre>' + esc(m.reply) + '</pre>' : '<div class="muted">处理中或无文本回复…</div>'}
          </div>
        \`).join("");
        root.innerHTML = composer + (items || '<div class="card"><div class="muted">暂无主会话消息。</div></div>');
        return;
      }

      // subtasks tab
      if (!state.subtasks.length) {
        root.innerHTML = '<div class="card"><div class="muted">暂无后台子任务记录。</div></div>';
        return;
      }
      root.innerHTML = state.subtasks.map((t) => {
        const sid = t.native_session_id || "";
        const canExport = sid && (t.target_provider === "copilot" || t.adapter === "copilot-acp");
        return \`
          <div class="card">
            <div class="row">
              <b>#\${esc(t.id)} \${esc(t.title || "子任务")}</b>
              <span class="pill \${t.status === "running" || t.status === "done" ? "ok" : ""}">\${esc(t.target_provider || "auto")} · \${esc(t.status)}</span>
            </div>
            <div class="muted">\${esc((t.progress || t.prompt || "").slice(0, 220))}</div>
            \${t.result ? '<pre>' + esc(String(t.result).slice(0, 1200)) + '</pre>' : ''}
            <div class="controls">
              <input type="text" data-msg-input="\${esc(t.id)}" placeholder="追加 Queue 或立即 Steer 指令…" />
              <button data-send-subtask="\${esc(t.id)}" data-mode="queue">Queue</button>
              <button class="primary" data-send-subtask="\${esc(t.id)}" data-mode="steer">Steer</button>
              \${canExport ? '<button data-export-sid="' + esc(sid) + '">转正导出</button>' : ''}
            </div>
          </div>
        \`;
      }).join("");
    }

    async function refresh() {
      try {
        state = await api("/api/snapshot");
      } catch (e) {
        state = { ...state, online: false, error: e.message };
      }
      render();
    }

    document.querySelector(".tabs").addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-tab]");
      if (!btn) return;
      activeTab = btn.dataset.tab;
      render();
    });

    document.getElementById("refreshBtn").addEventListener("click", () => void refresh());

    document.getElementById("content").addEventListener("click", async (e) => {
      const subBtn = e.target.closest("button[data-send-subtask]");
      if (subBtn) {
        const id = Number(subBtn.dataset.sendSubtask);
        const mode = subBtn.dataset.mode;
        const input = document.querySelector('input[data-msg-input="' + id + '"]');
        const content = (input?.value || "").trim();
        if (!content) return;
        try {
          await api("/api/subtask-message", { subtaskId: id, content, mode });
          input.value = "";
          showToast("已发送 " + mode.toUpperCase() + " 指令至子任务 #" + id);
          void refresh();
        } catch (err) { showToast(err.message, true); }
        return;
      }
      const appBtn = e.target.closest("button[data-approve]");
      if (appBtn) {
        try {
          await api("/api/resolve-approval", { approvalId: appBtn.dataset.approve, decision: appBtn.dataset.decision });
          showToast("审批操作已提交：" + appBtn.dataset.decision);
          void refresh();
        } catch (err) { showToast(err.message, true); }
        return;
      }
      const expBtn = e.target.closest("button[data-export-sid]");
      if (expBtn) {
        try {
          const res = await api("/api/export-session", { sessionId: expBtn.dataset.exportSid });
          showToast("已导出！可用: " + res.resumeCommand);
        } catch (err) { showToast(err.message, true); }
        return;
      }
      if (e.target.id === "chatSendBtn") {
        const input = document.getElementById("chatInput");
        const text = (input?.value || "").trim();
        if (!text) return;
        try {
          await api("/api/chat-send", { text });
          input.value = "";
          showToast("已发送至 Neko 主会话");
          void refresh();
        } catch (err) { showToast(err.message, true); }
      }
    });

    const es = new EventSource("/events");
    es.addEventListener("neko_update", () => void refresh());
    void refresh();
  </script>
</body>
</html>`;
}

function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"]/g, (ch) => ({
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
    }[ch]));
}
