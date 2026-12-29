import { useCallback, memo, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Check, ChevronDown, Gauge, MessageCircle } from "lucide-react";
import { CatThinking, Markdown, ChatInput, SendButton, QuoteButton, QuoteBlock } from "@neko/host-ui";
import { ProjectRequestError, type OwnerModel, type OwnerRoute, type TurnRoute, PROJECT_PLUGIN_ID, readProjectDraft, saveProjectDraft, type Project, type ProjectMessage, type ProjectsClient } from "./projects-client";
import { GitChanges } from "./project-git";
import { type ProjectEvents, Notice, Timestamp, useSnapshot, useSubmission } from "./project-shared";
import type { HostBridge } from "./workbench-bridge";

type ChatProps = {
  client: ProjectsClient;
  project: Project;
  bridge?: HostBridge;
  version: number;
  refresh: () => void;
  selected: boolean;
  subscribe: ProjectEvents;
  onRecent: (rows: ProjectMessage[]) => void;
  linkSession: (sid: string) => void;
};

const author = { user: "我", assistant: "项目负责人", system: "项目动态" };
const messageStates = new Map([
  ["queued", "排队中"], ["running", "处理中"], ["failed", "处理失败"], ["stopped", "已停止"], ["archived", "已归档"],
]);

type Quote = { quoted_role: "assistant" | "user"; quoted_text: string; reply_to: number };
const ChatMessage = memo(function ChatMessage({ message, quote, retry }: {
  message: ProjectMessage; quote?: (value: Quote) => void; retry?: (value: string) => void;
}) {
  const [copied, setCopied] = useState("");
  const { role, status, text, changes } = message;
  const git = !!changes?.length;
  if (message.initial && text.length > 160) return <details className="pr-message pr-original">
    <summary>创建时的完整要求 · {messageStates.get(status) || "已接收"}</summary>
    <p>{text}</p>
  </details>;
  return <article className="pr-message" data-role={role}>
    <div className="pr-meta">
      {git ? "Git 协作动态" : author[role]}<Timestamp value={message.created_at} />
      <span className={status === "failed" ? "pr-warn" : undefined}>{git && status === "done" ? "本轮处理结束" : messageStates.get(status)}</span>
    </div>
    {role === "assistant" && message.owner_route && <small className="pr-route-tag">
      请求目标 · {turnLabel(message.owner_route)}
    </small>}
    {git ? <GitChanges changes={changes} /> : status === "failed" && role === "assistant"
      ? <details className="pr-warn"><summary>这次回复未完成 · 查看原因</summary><p>{text}</p></details>
      : role === "user" ? <p>{text}</p> : <Markdown text={text} collapsibleCodeThreshold={25} />}
    {!git && role !== "system" && <div className="pr-msg-tools">
      <button type="button" onClick={async () => {
        try { await navigator.clipboard.writeText(text); setCopied("已复制"); }
        catch { setCopied("请手动复制"); }
      }}>{copied || "复制"}</button>
      {quote && status === "done" && <QuoteButton onQuote={quote}
        quote={{ quoted_role: role, quoted_text: text.slice(0, 500), reply_to: Number(message.id) }} />}
      {retry && role === "user" && (status === "failed" || status === "stopped") &&
        <button type="button" onClick={() => retry(text)}>重新编辑</button>}
    </div>}
  </article>;
});

function modelLabel(route?: OwnerModel | null) {
  return route ? [route.provider, route.model, route.effort].filter(Boolean).join(" · ") : "暂不可用";
}

function turnLabel(route: TurnRoute) {
  return (route.mode === "global" ? "跟随全局" : "项目指定") + " · " + modelLabel(route);
}

function OwnerSelector({ project, client }: Pick<ChatProps, "project" | "client">) {
  const [refresh, reload] = useState(0);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const { data, error, accept } = useSnapshot<OwnerRoute>(refresh + (project.active?.message_id ?? 0),
    signal => client.ownerRoute(project.id, signal), () => 60000,
    (old, next) => next.revision < old.revision ? old : next);
  const active = project.active;
  useEffect(() => setNotice(""), [active?.message_id]);

  const picker = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  useEffect(() => {
    if (!open) return;
    const outside = (e: Event) => {
      if (!picker.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("focusin", outside);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("focusin", outside);
    };
  }, [open]);

  async function change(model: OwnerModel | null) {
    if (!data || busy) return;
    setOpen(false);
    trigger.current?.focus();
    setBusy(true);
    setNotice("");
    try {
      const route = model ? { provider: model.provider, model: model.model, effort: model.effort } : null;
      accept(await client.setOwnerRoute(project.id, data.revision, route));
      setNotice(active ? "已保存，本轮不变，下一轮生效。" : "已保存，下一轮生效。");
    } catch (e) {
      setNotice(e instanceof ProjectRequestError && e.status === 409
        ? "其他窗口已修改设置，正在刷新，请重新选择。"
        : e instanceof Error ? e.message : "保存失败，请重试。");
      reload(n => n + 1);
    } finally {
      setBusy(false);
    }
  }

  const selected = data?.override;
  const current = selected ?? data?.global_default;
  const matches = (item: OwnerModel) => item.provider === current?.provider && item.model === current?.model;
  const levels = data?.items.find(matches)?.efforts ?? [];
  const visible = data?.items.filter(item => modelLabel(item).toLowerCase().includes(query.trim().toLowerCase()));
  const levelName = (value?: string | null) => value === "xhigh" ? "XHigh"
    : value ? value[0].toUpperCase() + value.slice(1) : "默认";
  const short = (item?: OwnerModel | null) => item?.model.split("/").pop() || "暂不可用";
  return <div className="pr-owner">
    {!data && !error && <div>正在读取模型…</div>}
    {active && <div>本轮请求目标 · {active.owner_route ? turnLabel(active.owner_route) : "等待选择模型"}</div>}
    {data && <div className="pr-picker" ref={picker} onKeyDown={event => {
      if (open && event.key === "Escape") {
        event.stopPropagation();
        setOpen(false);
        trigger.current?.focus();
      }
    }}>
      <button type="button" ref={trigger} aria-expanded={open} aria-label="项目负责人模型"
        title={modelLabel(current)} disabled={busy} onClick={() => { setQuery(""); setOpen(!open); }}>
        {active && "下一轮"}{!selected && <small>跟随全局</small>}
        <strong>{short(current)}</strong>
        {!!levels.length && <><Gauge size={15} />{levelName(data.effective_effort)}</>}
        <ChevronDown size={14} />
      </button>
      {open && <div className="pr-model-panel" role="group" aria-label="项目会话模型">
        {!!levels.length && current && <div className="pr-levels" role="group" aria-label="推理强度">
          <span>推理强度</span>
          {["", ...levels.filter(Boolean)].map(level => <button type="button" key={level}
            aria-pressed={(selected?.effort || "") === level}
            onClick={() => change({ ...current, effort: level || undefined })}>{levelName(level)}</button>)}
          {!selected && <small>调整强度会为本项目固定当前模型</small>}
        </div>}
        {data.items.length > 6 && <input type="search" aria-label="搜索模型" placeholder="搜索模型"
          value={query} onChange={event => setQuery(event.target.value)} />}
        <div className="pr-model-list">
          <button type="button" aria-pressed={!selected} onClick={() => change(null)}>
            <span>跟随全局<small>{modelLabel(data.global_default)}{data.global_availability !== "available" && " · 请检查配置"}</small></span>
            {!selected && <Check size={16} />}
          </button>
          {visible?.map(item => <button type="button" title={modelLabel(item)} key={modelLabel(item)}
            aria-pressed={!!selected && matches(item)} onClick={() => change(matches(item) && selected ? selected : item)}>
            <span>{short(item)}<small>{[item.provider, ...item.model.split("/").slice(0, -1)].join(" · ")}</small></span>
            {selected && matches(item) && <Check size={16} />}
          </button>)}
          {!visible?.length && query && <p>没有匹配的模型</p>}
        </div>
      </div>}
    </div>}
    {notice && <div role="status">{notice}</div>}
    {(error || data?.error) && <div role="alert" className="pr-warn">{error || data?.error}
      <button type="button" onClick={() => reload(n => n + 1)}>刷新模型</button>
    </div>}
  </div>;
}

export function ProjectChat({ client, project, bridge, version, refresh, selected, subscribe, linkSession, onRecent }: ChatProps) {
  const { id, status } = project;
  type Page = { items: ProjectMessage[]; has_more?: boolean };
  const latest = useRef<Page | undefined>(undefined);
  const [before, setBefore] = useState<number>();
  const [navigation, setNavigation] = useState(0);
  const pending = (row: ProjectMessage) => row.status === "running" || row.status === "queued";
  const { data: page, error } = useSnapshot(version + navigation, async signal => {
    const old = latest.current;
    // Only settled pages are append-only. Re-read in-flight rows to reflect receipts and cancellations.
    const after = !before && old?.has_more !== undefined && !old.items.some(pending)
      ? Number(old.items.at(-1)?.id) : undefined;
    const next = await client.messages(id, signal, before, after);
    if (after && old && !next.has_more) {
      const rows = [...old.items, ...next.items];
      next.items = rows.slice(-40);
      next.has_more = old.has_more || rows.length > 40;
    }
    if (!signal.aborted && !before) latest.current = next;
    return next;
  }, value => !before && (status === "running" || value?.items.some(pending)) ? 3000 : 15000);
  const messages = page?.items;
  useEffect(() => {
    if (page && !before && page === latest.current) {
      onRecent(page.items.filter(m => m.role === "assistant" && m.status === "done" && m.text.trim()).slice(-3).reverse());
    }
  }, [page, before, onRecent]);
  function navigate(cursor?: number) {
    follow.current = true;
    setBefore(cursor);
    setNavigation(n => n + 1);
  }
  const [quoted, setQuoted] = useState<Quote>();
  const [stopping, setStopping] = useState<number>();
  const [failedStop, setFailedStop] = useState<number>();
  const [stream, setStream] = useState<{ id: number; text: string }>();
  const current = status === "running" && !before ? project.active : null;
  useEffect(() => subscribe(event => {
    if (event.type === "offline" || event.type === "sync" || event.type === "server_restarting") {
      setStream(undefined);
    } else if (current && event.type === "plugin_event" && event.plugin_id === PROJECT_PLUGIN_ID &&
      event.event === "project_preview" && event.payload.project_id === id &&
      event.payload.message_id === current.message_id && typeof event.payload.preview === "string") {
      setStream({ id: current.message_id, text: event.payload.preview });
    }
  }), [subscribe, id, current?.message_id]);
  async function stop() {
    if (!current || stopping === current.message_id) return;
    setStopping(current.message_id);
    setFailedStop(undefined);
    try {
      await client.stop(id, current.message_id);
    } catch {
      setStopping(undefined);
      setFailedStop(current.message_id);
    } finally { refresh(); }
  }
  const preview = current && (stream?.id === current.message_id ? stream.text : current.preview);
  const [draft, setDraft] = useState("");
  const candidate = /[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/i.exec(draft)?.[0].toLowerCase();
  const [saved, setSaved] = useState(true);
  const edits = useRef(0);
  const storage = bridge?.storage;
  const send = useSubmission();
  const locked = status === "paused" || status === "archived";
  const log = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  const input = useRef<HTMLTextAreaElement>(null);

  const quote = useCallback((value: Quote) => {
    setQuoted(value);
    input.current?.focus();
  }, []);
  useEffect(() => {
    let active = true;
    readProjectDraft(id, storage).then(value => {
      if (active && !edits.current) setDraft(value);
    }, () => {
      if (active && !edits.current) setSaved(false);
    });
    return () => { active = false; };
  }, [id, storage]);

  function edit(text: string) {
    setDraft(text);
    const revision = ++edits.current;
    saveProjectDraft(id, text, storage).then(() => {
      if (revision === edits.current) setSaved(true);
    }, () => {
      if (revision === edits.current) setSaved(false);
    });
  }

  useLayoutEffect(() => {
    const node = log.current;
    if (node && follow.current) node.scrollTop = node.scrollHeight;
  }, [messages, selected, preview]);

  function submit() {
    if (locked || !draft.trim() || send.busy) return;
    const text = quoted
      ? "> " + (quoted.quoted_role === "user" ? "我" : "项目负责人") + "（引用）\n> " +
        quoted.quoted_text.replace(/\n/g, "\n> ") + "\n\n" + draft.trim()
      : draft.trim();
    void send.submit(text, async requestId => {
      await client.send(id, text, requestId);
      if (!log.current) return;
      if (before) navigate();
      follow.current = true;
      setQuoted(undefined);
      edit("");
      refresh();
      input.current?.focus();
    });
  }

  return <section className="pr-chat" aria-label="项目会话">
    <h3><MessageCircle aria-hidden />项目会话</h3>
    <OwnerSelector key={id} project={project} client={client} />
    <div ref={log} className="pr-log" role="log" onScroll={event => {
      const node = event.currentTarget;
      follow.current = node.scrollHeight - node.scrollTop - node.clientHeight < 48;
    }}>
      {(page?.has_more || before) && <div className="pr-history">
        {page?.has_more && <button onClick={() => navigate(Number(messages?.[0]?.id))}>查看更早消息</button>}
        {before && <button onClick={() => navigate()}>返回最新消息</button>}
      </div>}
      {!messages && !error && <p role="status">正在读取会话…</p>}
      {messages?.length === 0 && <p className="pr-empty">{locked ? "暂无消息" : "可以在这里给项目负责人补充要求。"}</p>}
      {messages?.map(message => <ChatMessage key={message.id} message={message}
        quote={locked || send.busy ? undefined : quote}
        retry={locked || send.busy || draft ? undefined : edit} />)}
      {current && <article className="pr-message pr-live" aria-live="off">
        <CatThinking key={current.message_id} since={current.started_at} liveStatus={current.title}
          stop={stop} stopping={stopping === current.message_id} />
        {preview && <p>{preview}</p>}
      </article>}
    </div>
    <div className="pr-bottom">
      {error && <Notice text={error} retry={refresh} />}
      {current && failedStop === current.message_id && <Notice text="无法停止这次回复，请核对最新进展。" />}
      {send.error && <Notice text={send.error} />}
      {!saved && <small role="alert">未能保存草稿，离开前请复制需要的内容。</small>}
      {locked ? <p className="pr-muted">{status === "paused"
        ? "项目已暂停，恢复后可继续会话。已开始的任务可能仍在运行。" : "项目已归档，仅供查阅。"}</p>
        : !ChatInput || !SendButton ? <Notice text="请先更新 Neko，再使用新版项目会话。" /> : <>
          {candidate && /codex|gpt|会话/i.test(draft) && !project.codex_sessions?.includes(candidate) &&
            <button type="button" disabled={send.busy} onClick={() => linkSession(candidate)}>
              关联此 Codex 会话 · {candidate.slice(0, 8)}…
            </button>}
          {quoted && <div className="pr-quoted"><QuoteBlock value={quoted} />
            <button disabled={send.busy} onClick={() => setQuoted(undefined)}>取消引用</button></div>}
          <div className="pr-compose">
            <ChatInput input={input} aria-label="项目消息" placeholder="给项目负责人发消息…"
              draft={draft} submit={submit} readOnly={send.busy} onChange={e => edit(e.target.value)} />
            <SendButton className="pr-primary" disabled={send.busy || !draft.trim()} onClick={submit} />
          </div>
        </>}
    </div>
  </section>;
}
