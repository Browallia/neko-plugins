import { memo, useEffect, useLayoutEffect, useRef, useState } from "react";
import { ArrowUp, MessageCircle } from "lucide-react";
import { Markdown } from "@neko/host-ui";
import { readProjectDraft, saveProjectDraft, type Project, type ProjectMessage, type ProjectsClient } from "./projects-client";
import { Notice, Timestamp, useSnapshot, useSubmission } from "./project-shared";
import type { HostBridge } from "./workbench-bridge";

type ChatProps = {
  client: ProjectsClient;
  project: Project;
  bridge?: HostBridge;
  version: number;
  refresh: () => void;
  selected: boolean;
};

const author = { user: "我", assistant: "项目负责人", system: "项目动态" };
const messageStates = new Map([
  ["queued", "排队中"], ["running", "处理中"], ["failed", "处理失败"], ["archived", "已归档"],
]);

const ChatMessage = memo(function ChatMessage({ message }: { message: ProjectMessage }) {
  const { role, status, text } = message;
  return <article className="pr-message" data-role={role}>
    <div className="pr-meta">
      {author[role]}<Timestamp value={message.created_at} />
      <span className={status === "failed" ? "pr-warn" : undefined}>{messageStates.get(status)}</span>
    </div>
    {role === "user" ? <p>{text}</p> : <Markdown text={text} collapsibleCodeThreshold={25} />}
  </article>;
});

export function ProjectChat({ client, project, bridge, version, refresh, selected }: ChatProps) {
  const { id, status } = project;
  const { data: messages, error } = useSnapshot(version, async signal => (await client.messages(id, signal)).items,
    rows => status === "running" || rows?.some(row => row.status === "running" || row.status === "queued") ? 3000 : 15000);
  const [draft, setDraft] = useState("");
  const [saved, setSaved] = useState(true);
  const edits = useRef(0);
  const storage = bridge?.storage;
  const send = useSubmission();
  const locked = status === "paused" || status === "archived";
  const log = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  const input = useRef<HTMLTextAreaElement>(null);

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
  }, [messages, selected]);

  function submit() {
    if (locked) return;
    const text = draft.trim();
    void send.submit(text, async requestId => {
      await client.send(id, text, requestId);
      if (!log.current) return;
      follow.current = true;
      edit("");
      refresh();
      input.current?.focus();
    });
  }

  return <section className="pr-chat" aria-label="项目会话">
    <h3><MessageCircle aria-hidden />项目会话</h3>
    <div ref={log} className="pr-log" role="log" onScroll={event => {
      const node = event.currentTarget;
      follow.current = node.scrollHeight - node.scrollTop - node.clientHeight < 48;
    }}>
      {!messages && !error && <p role="status">正在读取会话…</p>}
      {messages?.length === 0 && <p className="pr-empty">{locked ? "暂无消息" : "可以在这里给项目负责人补充要求。"}</p>}
      {messages?.map(message => <ChatMessage key={message.id} message={message} />)}
    </div>
    <div className="pr-bottom">
      {error && <Notice text={error} retry={refresh} />}
      {send.error && <Notice text={send.error} />}
      {!saved && <small role="alert">未能保存草稿，离开前请复制需要的内容。</small>}
      {locked ? <p className="pr-muted">{status === "paused"
        ? "项目已暂停，恢复后可继续会话。已开始的任务可能仍在运行。" : "项目已归档，仅供查阅。"}</p>
        : <form className="pr-compose" onSubmit={event => { event.preventDefault(); submit(); }}>
          <textarea ref={input} aria-label="项目消息" placeholder="给项目负责人留言…" rows={2}
            value={draft} readOnly={send.busy} onChange={event => edit(event.target.value)}
            onKeyDown={event => {
              if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing &&
                window.matchMedia("(pointer: fine)").matches) {
                event.preventDefault();
                submit();
              }
            }} />
          <button className="pr-primary" aria-label="发送" disabled={send.busy || !draft.trim()}>
            {send.busy ? "发送中…" : <ArrowUp aria-hidden />}
          </button>
        </form>}
    </div>
  </section>;
}
