import { useMemo, useState } from "react";
import { Archive, ChevronRight, FolderOpen, Plus, RefreshCw } from "lucide-react";
import { DialogClose, Markdown, ModalDialog, SheetHandle } from "@neko/host-ui";
import { createProjectsClient, parseProjectHash, projectHash, type Project, type ProjectApi, type ProjectsClient } from "./projects-client";
import { Notice, progress, Status, Timestamp, useRefresh, useSnapshot, useSubmission, type ProjectEvents } from "./project-shared";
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
  const { data, error } = useSnapshot(version, async signal => (await client.list(signal)).items, () => 30000);
  const active = (data ?? []).filter(p => p.status !== "archived");
  const archived = (data ?? []).filter(p => p.status === "archived");
  const needsAttention = (p: Project) => p.blocker || p.stale || p.status === "failed" || p.status === "waiting";

  function rows(items: Project[]) {
    return <div className="pr-list">{items.map(p => <button key={p.id} className="pr-row" onClick={() => open(p.id)}>
      <span className="pr-row-main">
        <span className="pr-line"><strong><Markdown compact="label" text={p.title || p.goal} /></strong><Status project={p} /></span>
        {p.summary || p.goal !== p.title ? <span className="pr-excerpt"><Markdown compact="label" text={p.summary || p.goal} /></span> : null}
        {p.blocker ? <span className="pr-warn pr-excerpt">受阻：<Markdown compact="label" text={p.blocker} /></span>
          : p.next_step && <span className="pr-excerpt">下一步：<Markdown compact="label" text={p.next_step} /></span>}
        <span className="pr-meta">
          {p.stale && <span className="pr-warn">进展可能已过时</span>}
          {!!p.criteria.length && <span>{progress(p)}</span>}
          {!!p.tasks.length && <span>{p.tasks.length} 项任务</span>}
          <Timestamp value={p.updated_at} />
        </span>
      </span>
      <ChevronRight aria-hidden />
    </button>)}</div>;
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
        <button className="pr-primary" onClick={() => setCreating(true)}><Plus aria-hidden />新建项目</button>
      </header>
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
    {creating && <CreateProject client={client} open={open} close={() => setCreating(false)} />}
  </div>;
}

function CreateProject({ client, open, close }: Pick<ListProps, "client" | "open"> & { close: () => void }) {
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
      void submit(JSON.stringify([goal.trim(), paths, background.trim()]), async requestId => {
        const project = await client.create(goal.trim(), requestId, paths, background.trim());
        if (form.isConnected) open(project.id);
      });
    }}>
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
