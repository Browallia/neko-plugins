import { SessionPicker } from "./project-sources";
import type { SessionItem } from "./projects-client";
import { useEffect, useMemo, useState } from "react";
import { Archive, ArchiveRestore, CheckSquare, ChevronRight, Square, FolderOpen, Plus, RefreshCw } from "lucide-react";
import { DialogClose, Markdown, ModalDialog, SheetHandle } from "@neko/host-ui";
import { createProjectsClient, parseProjectHash, projectHash, type Project, type ProjectApi, type ProjectsClient } from "./projects-client";
import { errorText, Notice, progress, Status, Timestamp, useRefresh, useSnapshot, useSubmission, type ProjectEvents } from "./project-shared";
import { Directories } from "./project-directories";
import { ProjectRoom } from "./project-room";
import type { HostBridge } from "./workbench-bridge";
import "./projects.css";

export default function ProjectsPanel({ api, subscribeEvents, bridge, routeHash, hash, writeHash }: {
  api: ProjectApi;
  bridge?: HostBridge;
  subscribeEvents: ProjectEvents;
  routeHash: string;
  hash: string;
  writeHash: (hash: string) => void;
}) {
  const client = useMemo(() => createProjectsClient(api), [api]);
  const id = parseProjectHash(hash, routeHash);
  return id
    ? <ProjectRoom key={id} id={id} client={client} subscribeEvents={subscribeEvents}
      bridge={bridge} returnHash={projectHash(id, routeHash)} back={() => writeHash(routeHash)} />
    : <ProjectList client={client} subscribeEvents={subscribeEvents} open={id => writeHash(projectHash(id, routeHash))} />;
}

type ListProps = { client: ProjectsClient; subscribeEvents: ProjectEvents; open: (id: string) => void };

function ProjectList({ client, subscribeEvents, open }: ListProps) {
  const [creating, setCreating] = useState(false);
  const { version, refresh } = useRefresh(subscribeEvents);
  const { data: page, error } = useSnapshot(version, signal => client.list(signal), () => 30000);
  const data = page?.items;
  const active = (data ?? []).filter(p => p.status !== "archived");
  const archived = (data ?? []).filter(p => p.status === "archived");
  const needsAttention = (p: Project) => p.blocker || p.stale || p.status === "failed" || p.status === "waiting";

  const [selecting, setSelecting] = useState(false);
  const [selected, setSelected] = useState<string[]>([]);
  const [confirm, setConfirm] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const locked = busy || !!error;
  const canArchiveQuickly = (p: Project) => !needsAttention(p) && p.status === "idle";
  const idle = active.filter(canArchiveQuickly);
  const quiet = idle.filter(p => !p.watch_status);
  const candidates = quiet.length ? quiet : idle;
  const chosen = active.filter(p => p.status !== "running" && selected.includes(p.id));
  const batchKey = JSON.stringify(chosen.map(p => [p.id, p.revision]));
  const limit = 50;

  useEffect(() => {
    if (!data) return;
    const eligible = new Set(data.filter(p => !["archived", "running"].includes(p.status)).map(p => p.id));
    setSelected(ids => ids.filter(id => eligible.has(id)));
    if (data.every(p => p.status === "archived")) setSelecting(false);
  }, [data]);

  function select(ids: string[]) {
    setConfirm("");
    setNotice("");
    setSelected(ids.slice(0, limit));
  }

  async function save(project?: Project) {
    if (locked) return;
    setBusy(true);
    setNotice("");
    setConfirm("");
    try {
      if (project) {
        await client.update(project.id, project.revision, { action: project.status === "archived" ? "unarchive" : "archive" });
      } else {
        const result = await client.archiveBatch(chosen.map(p => ({ project_id: p.id, expected_revision: p.revision })));
        setSelected(result.skipped.filter(s => s.reason !== "running").map(s => s.project_id));
        if (!result.skipped.length) setSelecting(false);
        else {
          const running = result.skipped.filter(s => s.reason === "running").length;
          const conflicts = result.skipped.length - running;
          setNotice("已归档 " + result.archived.length + " 个项目。" +
            (running ? running + " 个项目正在运行，已跳过。" : "") +
            (conflicts ? conflicts + " 个项目有变化或暂时无法归档，请核对后再试。" : ""));
        }
      }
    } catch (e) {
      setNotice(errorText(e));
    } finally {
      setBusy(false);
      refresh();
    }
  }

  function rows(items: Project[]) {
    return <div className="pr-list">{items.map(p => {
      const restore = p.status === "archived";
      const picking = selecting && !restore;
      const running = picking && p.status === "running";
      const checked = selected.includes(p.id);
      const key = p.id + ":" + p.revision;
      const shortcut = !selecting && (restore || canArchiveQuickly(p));
      return <div key={p.id} className="pr-row">
        <button type="button" className="pr-row-hit" role={picking ? "checkbox" : undefined}
          aria-checked={picking ? checked : undefined}
          disabled={picking && (locked || running || (!checked && chosen.length >= limit))}
          onClick={() => picking ? select(checked ? selected.filter(id => id !== p.id) : [...selected, p.id]) : open(p.id)}>
          {picking && (checked ? <CheckSquare aria-hidden /> : <Square aria-hidden />)}
          <span className="pr-row-main">
            <span className="pr-line"><strong><Markdown compact="label" text={p.title || p.goal} /></strong><Status project={p} /></span>
            {p.summary || p.goal !== p.title ? <span className="pr-excerpt"><Markdown compact="label" text={p.summary || p.goal} /></span> : null}
            {p.blocker ? <span className="pr-warn pr-excerpt">受阻：<Markdown compact="label" text={p.blocker} /></span>
              : p.next_step && <span className="pr-excerpt">下一步：<Markdown compact="label" text={p.next_step} /></span>}
            <span className="pr-meta">
              {p.stale && <span className="pr-warn">进展可能已过时</span>}
              {!!p.criteria.length && <span>{progress(p)}</span>}
              {!!p.tasks.length && <span>{p.tasks.length} 项任务</span>}
              {restore ? <span>归档于 <Timestamp value={p.archived_at || p.updated_at} /></span> : <Timestamp value={p.updated_at} />}
              {running && <span>进行中，请先进入项目暂停</span>}
            </span>
          </span>
          {!picking && <ChevronRight aria-hidden />}
        </button>
        {shortcut && <button type="button" className="pr-icon pr-row-archive" disabled={locked}
          aria-label={(restore ? "恢复 " : "归档 ") + (p.title || p.goal)} aria-expanded={confirm === key}
          onClick={() => setConfirm(confirm === key ? "" : key)}>
          {restore ? <ArchiveRestore aria-hidden /> : <Archive aria-hidden />}
        </button>}
        {shortcut && confirm === key && <div className="pr-confirm pr-row-confirm">
          <span>{restore ? "恢复后可继续对话。旧消息不会重新处理，Git 关注需重新添加。"
            : "归档后移入底部「已归档」，仅供查阅。" + (p.watch_status ? "将同时停止关注 Git 动态。" : "")}</span>
          <button onClick={() => setConfirm("")}>取消</button>
          <button disabled={locked} onClick={() => save(p)}>{restore ? "确认恢复" : "确认归档"}</button>
        </div>}
      </div>;
    })}</div>;
  }

  function group(label: string, items: Project[]) {
    return items.length ? <section>
      <h2>{label} <small>{items.length}</small></h2>
      {rows(items)}
    </section> : null;
  }

  return <div className="pr-root pr-inbox">
    <div className="pr-column">
      <header className="pr-line">
        <h1>项目</h1>
        <button className="pr-icon" aria-label="刷新项目列表" onClick={refresh}><RefreshCw aria-hidden /></button>
        {!!active.length && <button disabled={busy} onClick={() => { select([]); setSelecting(!selecting); }}>
          {selecting ? "完成" : "整理"}
        </button>}
        <button className="pr-primary" onClick={() => setCreating(true)}><Plus aria-hidden />新建项目</button>
      </header>
      {selecting && (confirm === batchKey ? <div className="pr-batch-bar pr-confirm">
        <span>归档已选的 {chosen.length} 个项目？归档后仅供查阅，未处理的消息将不再回复，关联的 Git 关注将停止。已派发的后台任务不会自动停止。</span>
        <button onClick={() => setConfirm("")}>取消</button>
        <button disabled={locked} onClick={() => save()}>确认归档</button>
      </div> : <div className="pr-batch-bar pr-actions">
        <button disabled={locked || !candidates.length} onClick={() => select(candidates.map(p => p.id))}>
          选本轮结束 ({Math.min(limit, candidates.length)})
        </button>
        {!!idle.length && !quiet.length && <span className="pr-muted">本轮结束的项目都有 Git 关注</span>}
        <span className="pr-muted">已选 {chosen.length} 项{chosen.length === limit && "（每次最多 50 项）"}</span>
        <button disabled={busy || !chosen.length} onClick={() => select([])}>取消选择</button>
        <button className="pr-primary" disabled={locked || !chosen.length} onClick={() => setConfirm(batchKey)}>
          归档所选 ({chosen.length})
        </button>
      </div>)}
      {notice && <Notice text={notice} />}
      {error && <Notice text={error} retry={refresh} />}
      {!data && !error && <p role="status">正在读取项目…</p>}
      {group("需要关注", active.filter(needsAttention))}
      {group("当前项目", active.filter(p => !needsAttention(p)))}
      {data && !active.length && <div className="pr-empty">
        <FolderOpen aria-hidden /><h2>还没有进行中的项目</h2>
        <p>用一句话写下目标，和项目负责人一起跟进进度、核对结果。</p>
      </div>}
      {!!archived.length && <details className="pr-archive">
        <summary><Archive aria-hidden />已归档 {archived.length}<ChevronRight aria-hidden /></summary>
        {rows(archived)}
      </details>}
    </div>
    {creating && <CreateProject picker={page?.session_picker} client={client} open={open} close={() => setCreating(false)} />}
  </div>;
}

function CreateProject({ client, open, close, picker }: Pick<ListProps, "client" | "open"> & { close: () => void; picker?: boolean }) {
  const [source, setSource] = useState<SessionItem>();
  const [paths, setPaths] = useState<string[]>([]);
  const [background, setBackground] = useState("");
  const [goal, setGoal] = useState("");
  const { busy, error, submit } = useSubmission();
  return <ModalDialog className="pr-sheet" sheet aria-label="新建项目" onDismiss={close}>
    <header data-sheet-header><SheetHandle /><h2>新建项目</h2><DialogClose /></header>
    <form onSubmit={event => {
      event.preventDefault();
      const form = event.currentTarget;
      if (!goal.trim()) return;
      const action = event.nativeEvent;
      void submit(JSON.stringify([goal.trim(), paths, background.trim(), source?.id]), async requestId => {
        const project = source
          ? await client.fromSession(action, source.id, goal.trim(), requestId, paths, background.trim())
          : await client.create(goal.trim(), requestId, paths, background.trim());
        if (form.isConnected) open(project.id);
      });
    }}>
      {picker && (source ? <section className="pr-source">
        <strong>将关联 · {source.title || source.id}</strong>
        <p>创建后负责人可查阅此会话。工作目录请单独选择。</p>
        <button type="button" disabled={busy} onClick={() => setSource(undefined)}>取消选择</button>
      </section> : <details className="pr-background">
        <summary>从 Codex 会话创建项目</summary>
        <SessionPicker client={client} busy={busy} choose={setSource} />
      </details>)}
      <label>项目目标
        <textarea name="goal" required rows={3} value={goal} disabled={busy} onChange={e => setGoal(e.target.value)}
          placeholder="例如，梳理新用户注册流程，找出最容易放弃的三步。" />
      </label>
      <details className="pr-background">
        <summary>补充背景或约束（可选）</summary>
        <label>保存到项目文档
          <textarea value={background} rows={5} disabled={busy} onChange={e => setBackground(e.target.value)}
            placeholder="已有决定、权限范围、参考链接… 支持 Markdown" />
        </label>
      </details>
      <Directories paths={paths} change={setPaths} disabled={busy} />
      {error && <Notice text={error} />}
      <button className="pr-primary" disabled={busy || !goal.trim()}>{busy ? "创建中…" : "创建项目"}</button>
    </form>
  </ModalDialog>;
}
