import { useEffect, useState } from "react";
import { DialogClose, ModalDialog, SheetHandle } from "@neko/host-ui";
import { codexSessionId, type Project, type ProjectChange, type ProjectsClient } from "./projects-client";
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
