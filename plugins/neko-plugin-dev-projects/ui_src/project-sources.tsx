import { useEffect, useState } from "react";
import { DialogClose, ModalDialog, SheetHandle } from "@neko/host-ui";
import { codexSessionId, type Project, type ProjectChange, type ProjectsClient, type SessionItem } from "./projects-client";
import { errorText, Notice } from "./project-shared";

function History({ client, id, session }: { client: ProjectsClient; id: string; session: string }) {
  const [before, setBefore] = useState<number>();
  const [page, setPage] = useState<Awaited<ReturnType<ProjectsClient["history"]>>>();
  const [error, setError] = useState("");
  useEffect(() => {
    const c = new AbortController();
    setPage(undefined);
    setError("");
    client.history(id, session, c.signal, before).then(
      value => { if (!c.signal.aborted) setPage(value); },
      e => { if (!c.signal.aborted) setError(errorText(e)); },
    );
    return () => c.abort();
  }, [client, id, session, before]);
  return <section className="pr-history-page">
    {error ? <Notice text={error} /> : !page ? <p>正在读取…</p> : <>
      {page.next_before && <button type="button" onClick={() => setBefore(page.next_before)}>查看更早内容</button>}
      {!page.messages.length && <p>这页没有可显示的对话。</p>}
      {page.messages.map((m, i) => <article key={i}>
        <strong>{m.role === "user" ? "我" : "Codex"}</strong>
        <p>{m.text}{m.truncated && "…（已节选）"}</p>
      </article>)}
    </>}
    {before && <button type="button" onClick={() => setBefore(undefined)}>返回最新内容</button>}
  </section>;
}

export function SessionPicker({ client, project, choose, busy }: {
  client: ProjectsClient; project?: Project; choose: (item: SessionItem) => void; busy: boolean;
}) {
  const [query, setQuery] = useState("");
  const [items, setItems] = useState<SessionItem[]>();
  const [next, setNext] = useState<number | null>(null);
  const [scope, setScope] = useState("");
  const [preview, setPreview] = useState<{ id: string; lines: string[] }>();
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const locked = busy || pending;
  async function load(event: Event, id?: string, offset = 0) {
    setError(""); setPending(true); setPreview(undefined);
    try {
      const page = await client.choices(event, query.trim(), id, offset);
      setItems(page.items); setNext(page.next_offset); setScope(id ?? "");
    } catch (e) { setItems(undefined); setNext(null); setError(errorText(e)); }
    finally { setPending(false); }
  }
  async function inspect(event: Event, id: string) {
    setPreview(undefined); setError("");
    if (preview?.id === id) return;
    setPending(true);
    try {
      const page = await client.preview(event, id);
      setPreview({ id, lines: page.messages.map(m => (m.role === "user" ? "我" : "Codex") + " · " + m.text + (m.truncated ? "…" : "")) });
    } catch (e) { setError(errorText(e)); }
    finally { setPending(false); }
  }
  const current = project?.workdirs?.length ? project.id : undefined;
  return <section className="pr-native" aria-label="选择本机 Codex 会话">
    <label>选择本机 Codex 会话
      <input type="text" placeholder="搜索标题或工作目录" maxLength={160} value={query} disabled={locked}
        onChange={e => { setQuery(e.target.value); setItems(undefined); setNext(null); setPreview(undefined); }}
        onKeyDown={e => { if (e.key === "Enter" && !e.nativeEvent.isComposing) {
          e.preventDefault(); void load(e.nativeEvent, scope || undefined);
        } }} />
    </label>
    <div className="pr-actions">
      {current && <button type="button" disabled={locked} aria-pressed={!!items && !!scope}
        onClick={e => void load(e.nativeEvent, current)}>当前项目目录</button>}
      <button type="button" disabled={locked} aria-pressed={!!items && !scope}
        onClick={e => void load(e.nativeEvent)}>{query.trim() ? "搜索全部" : "浏览全部"}</button>
    </div>
    <small>仅显示本机未归档会话。预览不会把内容发给负责人。</small>
    {pending && <p role="status">正在读取…</p>}
    {error && <Notice text={error} />}
    {items && !items.length && <p>没有匹配的会话，试试其他标题或目录。</p>}
    {items?.map(item => {
      const linked = project?.codex_sessions?.includes(item.id);
      return <article key={item.id} className="pr-source">
        <strong>{item.title || "未命名会话"}</strong>
        <small>{item.workdir} · {new Date(item.updated_at * 1000).toLocaleString()} · {item.id.slice(0, 8)}</small>
        <div className="pr-actions">
          <button type="button" disabled={locked} aria-expanded={preview?.id === item.id}
            onClick={e => void inspect(e.nativeEvent, item.id)}>{preview?.id === item.id ? "收起" : "预览"}</button>
          <button type="button" disabled={locked || linked || (project?.codex_sessions?.length ?? 0) >= 12}
            onClick={() => choose(item)}>{linked ? "已关联" : project ? "关联到项目" : "用于新项目"}</button>
        </div>
        {preview?.id === item.id && <div className="pr-sample">
          {preview.lines.length ? preview.lines.map((line, i) => <p key={i}>{line}</p>) : "暂无可预览消息"}
        </div>}
      </article>;
    })}
    {next != null && <button type="button" disabled={locked} onClick={e => void load(e.nativeEvent, scope || undefined, next)}>查看更早会话</button>}
  </section>;
}

export function CodexDialog({ project, client, busy, error, update, close, initial }: {
  initial: string;
  project: Project; client: ProjectsClient; busy: boolean; error: string;
  update: (changes: ProjectChange) => Promise<boolean>; close: () => void;
}) {
  const [input, setInput] = useState(initial);
  const [selected, select] = useState("");
  const links = project.codex_sessions ?? [];
  const archived = project.status === "archived";
  const readable = !archived && !project.codex_access_denied;
  const sid = codexSessionId(input);
  useEffect(() => {
    if (!readable || !links.includes(selected)) select("");
  }, [readable, selected, links]);
  return <ModalDialog sheet className="pr-sheet" aria-label="Codex 会话" onDismiss={close}>
    <header data-sheet-header><SheetHandle /><h2>Codex 会话</h2><DialogClose /></header>
    <form onSubmit={async e => {
      e.preventDefault();
      if (!busy && readable && sid && !links.includes(sid) && await update({ codex_sessions: [...links, sid] })) {
        select(sid);
        setInput("");
      }
    }}>
      <p>关联到「{project.title}」（{project.id}）后，项目负责人可按需读取这台电脑上的用户消息和最终答复。只保存 ID，不会在原会话中发言。</p>
      {archived && <Notice text="项目已归档，无法查阅会话" />}
      {project.codex_access_denied && <Notice text="无权查阅本机 Codex 会话" />}
      {readable && project.session_picker && <SessionPicker client={client} project={project} busy={busy}
        choose={item => { void update({ codex_sessions: [...links, item.id] }).then(ok => { if (ok) select(item.id); }); }} />}
      {readable && <label>本机 Codex 会话 ID
        <input type="text" required value={input} disabled={busy} placeholder="粘贴完整会话 ID 或链接"
          onChange={e => setInput(e.target.value)} spellCheck={false} />
        <button className="pr-primary" disabled={busy || !sid || links.includes(sid) || links.length >= 12}>关联会话</button>
      </label>}
      {input.trim() && !sid && <Notice text="请填写一条完整的 Codex 会话 ID 或链接" />}
      {links.length >= 12 && <Notice text="每个项目最多关联 12 条会话" />}
      {error && <Notice text={error} />}
      {links.map(id => <section className="pr-source" key={id}>
        <code>{id}</code>
        <div className="pr-actions">
          <button type="button" disabled={!readable} aria-expanded={selected === id} onClick={() => select(selected === id ? "" : id)}>
            {selected === id ? "收起" : "查阅对话"}
          </button>
          {!archived && <button type="button" disabled={busy} onClick={() => {
            if (selected === id) select("");
            void update({ codex_sessions: links.filter(value => value !== id) });
          }}>解除关联</button>}
        </div>
        {readable && selected === id && <History id={project.id} session={id} client={client} />}
      </section>)}
    </form>
  </ModalDialog>;
}
