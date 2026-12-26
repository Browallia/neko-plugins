import { memo, useCallback, useEffect, useLayoutEffect, useReducer, useRef, useState } from "react";
import { ArrowDown, ArrowUp, SlidersHorizontal, X } from "lucide-react";
import type { HostBridge } from "./workbench-bridge";
import type { Quote } from "./host-types";
import {
  CatThinking, cleanStreamingDecisionText, Markdown, QuoteBlock, QuoteButton, ToolChips,
} from "@neko/host-ui";
import {
  createOptimisticMessage, messageKey, readProjectDraft, reconcileMessages, saveProjectDraft,
  type FeedMessage, type OptimisticMessage, type ProjectEvent, type ProjectFeedPage,
  type ProjectLiveStatus, type ProjectsClient,
} from "./projects-client";
import { errorText, Notice, useProjectEvents, type ProjectEvents } from "./project-shared";

type ChatProps = {
  client: ProjectsClient;
  id: string;
  subscribeEvents: ProjectEvents;
  archived: boolean | undefined;
  hasDesktopAnchor?: boolean;
  bridge?: HostBridge;
  showSquad: () => void;
};

type Delta = Extract<ProjectEvent, { type: "project_message_delta" }>;
type Feed = {
  messages: FeedMessage[];
  pending: Map<number, Delta>;
  runState?: ProjectFeedPage["run_state"];
  cursor?: string | null;
  latestId?: number;
};
type Action =
  | { type: "page"; page: ProjectFeedPage; before?: string }
  | { type: "sync" }
  | { type: "message"; message: FeedMessage }
  | Delta
  | Extract<ProjectEvent, { type: "project_turn_done" }>;

function inChat(messages: FeedMessage[], event: Delta) {
  return messages.some(m => m.id === event.message_id || m.request_id === event.request_id);
}

function reduceFeed(feed: Feed, action: Action): Feed {
  const { messages } = feed;
  if (action.type === "sync") return { ...feed, pending: new Map() };
  if (action.type === "message") return { ...feed, messages: reconcileMessages(messages, action.message) };
  if (action.type === "project_message_delta" && inChat(messages, action)) {
    return { ...feed, messages: reconcileMessages(messages, action), runState: "running" };
  }
  // An anchor delta can beat its user message during the initial load.
  const pending = new Map(feed.pending);
  if (action.type === "project_message_delta") {
    const previous = pending.get(action.message_id);
    if (previous && action.seq <= previous.seq) return feed;
    pending.set(action.message_id, { ...action, delta: (previous?.delta ?? "") + action.delta,
      activities: action.activities ?? previous?.activities });
    return { ...feed, pending };
  }
  if (action.type === "project_turn_done") {
    pending.delete(action.message_id);
    const finished = messages.map(m => m.id === action.message_id && m.status === "running"
      ? { ...m, status: action.status } : m);
    return { ...feed, pending, messages: finished };
  }
  const { page, before } = action;
  const older = before !== undefined;
  if (older && before !== feed.cursor) return feed;
  // IDs are shared with slots, so arithmetic on adjacent IDs cannot detect
  // gaps. Compare pages against the last confirmed snapshot, not live echoes.
  const first = page.messages.at(0)?.id;
  const gap = !older && first !== undefined && feed.latestId !== undefined && first > feed.latestId;
  const prepend = older || feed.cursor === undefined || gap;
  const kept = gap ? messages.filter(m => typeof m.id === "string" || m.id >= first) : messages;
  let merged = reconcileMessages(kept, page.messages);
  if (prepend) {
    // Deltas and local sends may have beaten the initial server page.
    const order = new Map(page.messages.map((m, i) => [messageKey(m), i]));
    merged.sort((a, b) => (order.get(messageKey(a)) ?? order.size) - (order.get(messageKey(b)) ?? order.size));
  }
  for (const [id, event] of pending) {
    if (!inChat(merged, event)) continue;
    const snapshot = merged.find(m => m.id === id)?.text;
    const delta = snapshot && event.delta.startsWith(snapshot) ? event.delta.slice(snapshot.length) : event.delta;
    merged = reconcileMessages(merged, { ...event, delta });
    pending.delete(id);
  }
  return {
    messages: merged, pending,
    runState: older ? feed.runState : page.run_state,
    cursor: prepend ? page.next_cursor : feed.cursor,
    latestId: older ? feed.latestId : (page.messages.at(-1)?.id ?? 0),
  };
}

type ForgeRow = {
  tag: string;
  text: string;
  url?: string;
};

type ForgeCardData = {
  title: string;
  rows: ForgeRow[];
  peer?: string;
  count: number;
};

function stripMd(raw: string): string {
  return raw
    .replace(/\[([^\]]+)\]\((https?:\/\/[^)]+)\)/g, "$1")
    .replace(/[*`]/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

function parseForgeRow(line: string): ForgeRow {
  const clean = line.replace(/^\s*-\s*/, "").trim();
  const linkedTag = /^\[([^\]]+)\]\((https?:\/\/[^)]+)\)\s*(.*)$/.exec(clean);
  if (linkedTag) {
    return { tag: linkedTag[1], url: linkedTag[2], text: stripMd(linkedTag[3]) };
  }
  const urlMatch = /(?:·\s*\[查看\]\((https?:\/\/[^)]+)\)|—\s*(https?:\/\/\S+))\s*$/.exec(clean);
  const url = urlMatch ? (urlMatch[1] || urlMatch[2]) : undefined;
  const withoutUrl = urlMatch ? clean.slice(0, urlMatch.index).trim() : clean;
  const tagMatch = /^\*{0,2}\[([^\]]+)\]\*{0,2}\s*(.*)$/.exec(withoutUrl);
  if (tagMatch) {
    const rawTag = tagMatch[1];
    const tagMap: Record<string, string> = {
      comment_added: "新评论",
      mr_discovered: "新 PR/MR",
      mr_updated: "待触发 CI",
      mr_attention: "需关注",
      mr_merged: "已合入",
      peer_hold: "对方等待",
    };
    return { tag: tagMap[rawTag] || rawTag, text: stripMd(tagMatch[2]), url };
  }
  return { tag: "动态", text: stripMd(withoutUrl), url };
}

function parseForgeCard(role: string, text: string): ForgeCardData | null {
  if (role !== "user" || !text) return null;
  const trimmed = text.trim();
  const isNew = trimmed.startsWith("[Git 更新]");
  const isMid = trimmed.startsWith("[Git 外部动态");
  const isOld = trimmed.startsWith("[Forge 外部协作增量");
  if (!isNew && !isMid && !isOld) return null;

  const lines = trimmed.split("\n");
  const rows: ForgeRow[] = [];
  let peer = "";
  for (const raw of lines.slice(1)) {
    const s = raw.trim();
    if (!s) continue;
    if (s.startsWith("- ")) {
      rows.push(parseForgeRow(s));
    } else if (s.startsWith("对方状态：") || s.startsWith("旁路：") || s.startsWith("旁路状态：") || s.startsWith("[旁路在忙态]")) {
      peer = s.replace(/^(?:对方状态：|旁路：|旁路状态：|\[旁路在忙态\]\s*)/, "").trim();
    }
  }
  const title = isNew
    ? lines[0].replace(/^\[Git 更新\]\s*/, "").trim()
    : (rows[0]?.text.slice(0, 48) || `Git 更新（${rows.length || 1} 条）`);
  return { title, rows, peer: peer || undefined, count: rows.length || 1 };
}

function formatElapsed(ms: number): string {
  const secs = Math.max(0, Math.floor(ms / 1000));
  if (secs < 60) return `${secs}s`;
  const mins = Math.floor(secs / 60);
  const rem = secs % 60;
  return mins < 60 ? `${mins}m ${String(rem).padStart(2, "0")}s` : `${Math.floor(mins / 60)}h ${mins % 60}m`;
}

const MessageBody = memo(function MessageBody({ message, readOnly, onQuote }: {
  message: FeedMessage;
  readOnly: boolean;
  onQuote: (value: Quote) => void;
}) {
  const { role, id, text, activities } = message;
  const forgeCard = parseForgeCard(role, text);
  if (forgeCard) {
    return <details className="pr-forge-card">
      <summary>
        <span className="pr-forge-dot" aria-hidden />
        <span className="pr-forge-label">Git 更新</span>
        <span className="pr-forge-summary">{forgeCard.title}</span>
      </summary>
      <div className="pr-forge-body">
        {forgeCard.rows.map((row, idx) => <div key={idx} className="pr-forge-row">
          <span className="pr-forge-tag">{row.tag}</span>
          <span className="pr-forge-text">{row.text}</span>
          {row.url && <a className="pr-forge-link" href={row.url} target="_blank" rel="noreferrer">查看</a>}
        </div>)}
        {forgeCard.peer && <div className="pr-forge-peer">对方状态 · {forgeCard.peer}</div>}
      </div>
    </details>;
  }
  const streaming = role === "assistant" && message.status === "running";
  const display = streaming ? cleanStreamingDecisionText(text).display : text;
  const tools = activities.map(step => ({
    id: step.id,
    name: step.name || step.kind,
    summary: step.summary || step.title,
    pending: step.pending ?? step.status === "running",
    ok: step.ok ?? step.status !== "failed",
  }));
  return <>
    <div className="pr-bubble">
      {role !== "user" && <small>{role === "system" ? "系统" : "主会话"}</small>}
      <QuoteBlock value={message} />
      <ToolChips items={tools} />
      {role === "user" ? <div className="text"><Markdown text={text} inline /></div>
        : <Markdown text={display} collapsibleCodeThreshold={25} />}
      {streaming && <div className="pr-stream">
        <CatThinking liveStatus={tools.find(step => step.pending)?.summary} />
        <span className="pr-cursor" aria-label="生成中" />
      </div>}
    </div>
    {!readOnly && typeof id === "number" && role !== "system" && !streaming && text.trim() &&
      <div className="pr-quote-action">
        <QuoteButton quote={{ reply_to: id, quoted_role: role, quoted_text: text }} onQuote={onQuote} />
      </div>}
  </>;
});

export function ProjectChat({ client, id, subscribeEvents, archived, hasDesktopAnchor, bridge, showSquad }: ChatProps) {
  const [feed, dispatch] = useReducer(reduceFeed, { messages: [], pending: new Map() });
  const [version, refresh] = useReducer(v => v + 1, 0);
  const [live, setLive] = useState<ProjectLiveStatus>({ status: "idle" });
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [draft, setDraft] = useState("");
  const draftRevision = useRef(0);
  const draftStorage = bridge?.storage;
  const [quote, setQuote] = useState<Quote>();
  const input = useRef<HTMLTextAreaElement>(null);
  const selectQuote = useCallback((value: Quote) => {
    setQuote(value);
    input.current?.focus({ preventScroll: true });
  }, []);
  const [draftSaved, setDraftSaved] = useState(true);
  useEffect(() => {
    let active = true;
    // A slow read must not replace a draft the user has already edited.
    readProjectDraft(id, draftStorage).then(value => {
      if (active && draftRevision.current === 0) setDraft(value);
    }, () => {
      if (active && draftRevision.current === 0) setDraftSaved(false);
    });
    return () => { active = false; };
  }, [id, draftStorage]);
  const [error, setError] = useState("");
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [atEnd, setAtEnd] = useState(true);
  const scroll = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  const anchor = useRef<number | null>(null);
  const readOnly = archived !== false;
  const hasLocalStreaming = feed.messages.some(m => m.role === "assistant" && m.status === "running");

  // Poll live Codex Desktop turn status ONLY when this room actually binds a desktop anchor.
  useEffect(() => {
    if (readOnly || !hasDesktopAnchor) {
      setLive({ status: "idle" });
      return;
    }
    let active = true;
    let wasRunning = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const ctrl = new AbortController();
    async function poll() {
      const next = await client.live(id, ctrl.signal);
      if (!active || ctrl.signal.aborted) return;
      setLive(next);
      const running = next.status === "running";
      if (wasRunning && !running) refresh();
      wasRunning = running;
      timer = setTimeout(() => void poll(), running ? 1500 : 4000);
    }
    void poll();
    return () => {
      active = false;
      ctrl.abort();
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [client, id, readOnly, hasDesktopAnchor]);

  useEffect(() => {
    if (live.status !== "running") return;
    const tick = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(tick);
  }, [live.status]);

  useProjectEvents(subscribeEvents, event => {
    if (event.type === "sync") {
      dispatch(event);
      return refresh();
    }
    if (event.project_id !== id || event.slot_id || event.type === "project_updated") return;
    if (event.type !== "project_turn_started") dispatch(event);
    if (event.type !== "project_message_delta") refresh();
  });

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    client.messages(id, null, signal).then(page => {
      if (signal.aborted) return;
      dispatch({ type: "page", page });
      setError("");
    }, e => {
      if (!signal.aborted) setError(errorText(e));
    });
    return () => controller.abort();
  }, [id, client, version]);

  useLayoutEffect(() => {
    const node = scroll.current!;
    if (anchor.current !== null) {
      node.scrollTop = node.scrollHeight - anchor.current;
      anchor.current = null;
    } else if (follow.current) node.scrollTop = node.scrollHeight;
  }, [feed.messages]);

  async function loadOlder() {
    if (!feed.cursor || loadingOlder) return;
    setLoadingOlder(true);
    try {
      const page = await client.messages(id, feed.cursor);
      const node = scroll.current;
      if (!node) return;
      anchor.current = node.scrollHeight - node.scrollTop;
      dispatch({ type: "page", page, before: feed.cursor });
      setError("");
    } catch (e) { setError(errorText(e)); }
    finally { setLoadingOlder(false); }
  }

  function edit(text: string) {
    setDraft(text);
    const revision = ++draftRevision.current;
    saveProjectDraft(id, text, draftStorage).then(() => {
      if (draftRevision.current === revision) setDraftSaved(true);
    }, () => {
      if (draftRevision.current !== revision) return;
      setDraftSaved(false);
      void bridge?.ui.toast("无法保存项目草稿，当前输入仍在。", "warn").catch(() => {});
    });
  }
  async function send(local: OptimisticMessage) {
    follow.current = true;
    setAtEnd(true);
    dispatch({ type: "message", message: { ...local, status: "sending", error: undefined } });
    try {
      const { text, request_id, reply_to, quoted_role, quoted_text } = local;
      const { message } = await client.send(id, { text, request_id, reply_to, quoted_role, quoted_text });
      dispatch({ type: "message", message });
    } catch (e) {
      dispatch({ type: "message", message: { ...local, status: "failed", error: errorText(e) } });
    }
  }
  function submit() {
    if (readOnly || !draft.trim()) return;
    void send(createOptimisticMessage(draft.trim(), undefined, quote));
    setQuote(undefined);
    edit("");
  }
  return <>
    <div ref={scroll} className="pr-feed" role="log" aria-label="项目主聊" onScroll={e => {
      const node = e.currentTarget;
      follow.current = node.scrollHeight - node.scrollTop - node.clientHeight < 48;
      setAtEnd(follow.current);
    }}>
      <div className="pr-column">
        {feed.cursor && <button className="pr-older" onClick={loadOlder} disabled={loadingOlder}>
          {loadingOlder ? "读取中…" : "查看更早的消息"}
        </button>}
        {!feed.messages.length && !error && <div className="pr-empty">
          {feed.cursor === undefined ? "读取主聊中…" : archived ? "暂无消息" : "说说下一步想推进的事"}
        </div>}
        {feed.messages.map(message => <article key={messageKey(message)} className="pr-message"
          data-role={parseForgeCard(message.role, message.text) ? "forge" : message.role}>
          <MessageBody message={message} readOnly={readOnly} onQuote={selectQuote} />
          {message.status === "sending" && <small>发送中…</small>}
          {message.status === "queued" && <small>排队中</small>}
          {message.status === "failed" && ("error" in message
            ? <div className="pr-notice" role="alert">{message.error}
              <button disabled={readOnly} onClick={() => void send(message)}>重发</button>
            </div> : <small>本轮执行失败</small>)}
        </article>)}
        {live.status === "running" && !hasLocalStreaming && <article className="pr-message pr-live-banner" data-role="assistant">
          <div className="pr-live-head">
            <span className="pr-live-pulse" aria-hidden />
            <strong>桌面主会话运行中</strong>
            {live.started_at && <span className="pr-live-timer">已运行 {formatElapsed(nowMs - live.started_at)}</span>}
            {!!live.step_count && <small>第 {live.step_count} 步</small>}
          </div>
          {live.current_step && <div className="pr-live-step">
            <span>{live.current_step.title}</span>
            {live.current_step.summary && <code>{live.current_step.summary}</code>}
          </div>}
          {!!live.recent_steps?.length && <ToolChips items={live.recent_steps.map(step => ({
            id: step.id,
            name: step.name || step.kind,
            summary: step.summary || step.title,
            pending: step.status === "running",
            ok: step.status !== "failed",
          }))} />}
        </article>}
      </div>
    </div>
    <div className="pr-column pr-bottom">
      {!atEnd && <button className="pr-jump" aria-label="回到最新消息" onClick={() => {
        const node = scroll.current!;
        node.scrollTop = node.scrollHeight;
      }}><ArrowDown aria-hidden /></button>}
      {error && <Notice text={error} retry={refresh} />}
      {!draftSaved && <small role="alert">浏览器无法保存草稿</small>}
      {feed.runState === "waiting_approval" && <small>主会话等待审批</small>}
      {quote && <div className="quote-preview">
        <QuoteBlock value={quote} />
        <button type="button" aria-label="取消引用" onClick={() => setQuote(undefined)}><X aria-hidden /></button>
      </div>}
      <form className="pr-compose" onSubmit={e => { e.preventDefault(); submit(); }}>
        <button type="button" disabled={archived === undefined} onClick={showSquad} aria-label="打开小队详情"><SlidersHorizontal aria-hidden /></button>
        <textarea ref={input} value={draft} rows={1} disabled={readOnly} aria-label="主聊消息"
          placeholder={archived === undefined ? "正在读取项目…" : readOnly ? "已归档，恢复后可继续" : "发消息给主会话…"}
          onChange={e => edit(e.target.value)}
          onKeyDown={e => {
            if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing && window.matchMedia("(pointer: fine)").matches) {
              e.preventDefault();
              submit();
            }
          }} />
        <button className="pr-primary" disabled={!draft.trim() || readOnly} aria-label="发送"><ArrowUp aria-hidden /></button>
      </form>
    </div>
  </>;
}
