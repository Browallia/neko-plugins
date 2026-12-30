import { memo, useEffect, useRef, useState } from "react";
import { ChevronRight, Circle, CircleCheck, FileText, ListChecks, Pencil, Target, Workflow } from "lucide-react";
import { Markdown } from "@neko/host-ui";
import { projectRequestId, type ProjectsClient, type Project, type ProjectChange, type ProjectMessage } from "./projects-client";
import { progress, taskLabels, Timestamp } from "./project-shared";
import { Tracks, monitoringInfo } from "./project-git";
import type { HostBridge } from "./workbench-bridge";

type WorkProps = {
  client?: ProjectsClient;
  refresh?: () => void;
  project: Project;
  bridge?: HostBridge;
  recent?: ProjectMessage[];
  busy: boolean;
  update: (change: ProjectChange) => Promise<boolean>;
};

function Brief({ next = false, text }: { next?: boolean; text: string }) {
  const label = next ? "下一步" : "进展";
  const [open, setOpen] = useState(false);
  const long = text.length > (next ? 72 : 100) || text.split("\n").length > 2;
  // Preserve Markdown links. Only split a short plain opening sentence or line.
  const lead = !next && !long && text.match(/^([^\n。！？]{1,34})(?:[。！？]|\n|$)/);
  const headline = lead && !/[\[\]\x60*_]/.test(lead[1]) ? lead[0].trim() : "";
  const rest = text.slice(headline.length).trim();
  return <div className="pr-brief">
    {headline && <h4>{headline}</h4>}
    {rest && <p className={long && !open ? "pr-preview" : undefined}>
      {next && <strong>{label}</strong>}
      <Markdown compact={long && !open ? "label" : "links"} text={rest} />
    </p>}
    {long && <button aria-expanded={open} onClick={() => setOpen(!open)}>
      {open ? "收起" : "查看完整"}{label}
    </button>}
  </div>;
}

function OverviewMore({ project, recent, checked }: {
  project: Project; recent: ProjectMessage[]; checked?: string;
}) {
  const [open, setOpen] = useState(false);
  const group = "overview-" + project.id;
  return <div className="pr-more">
    {project.summary && project.goal && project.goal !== project.summary && <details name={group}>
      <summary>项目目标<ChevronRight aria-hidden /></summary>
      <div><Markdown compact="links" text={project.goal} /></div>
    </details>}
    {!!recent.length && <details name={group} onToggle={event => setOpen(event.currentTarget.open)}>
      <summary>最近动态<ChevronRight aria-hidden /></summary>
      {open && <div>{recent.map(message => <div key={message.id} className="pr-recent">
        <Timestamp value={message.created_at} />
        <Markdown compact="links" text={message.text.trim().split("\n")[0].replace(/^#{1,6}\s+/, "")} />
      </div>)}</div>}
    </details>}
    <small>{checked ? "上次检查" : "更新于"} <Timestamp value={checked || project.updated_at} compact /></small>
  </div>;
}

export function ProjectWork({ client, refresh, project, bridge, busy, update, recent = [] }: WorkProps) {
  const { checked, automatic } = monitoringInfo(project.monitoring);
  const inactive = project.status === "paused" || project.status === "archived";
  const decision = !inactive && !!project.blocker;
  return <section className="pr-work" aria-label="项目进展">
    <div className="pr-section pr-overview">
      <div className="pr-line">
        <h3><Target aria-hidden />交付进展</h3>
        {decision ? <span className="pr-badge pr-warn">待你决定</span>
          : automatic && !project.stale && ["idle", "running"].includes(project.status)
            ? <span className="pr-badge">自动跟进中</span> : null}
      </div>
      {project.stale && <p className="pr-warn">进展可能已过时，请向负责人核实。</p>}
      {project.blocker && <p className="pr-blocker"><Markdown compact="links" text={project.blocker} /></p>}
      <Brief text={project.summary || project.goal} />
      <Tracks project={project} />
      {project.next_step && <Brief next text={project.next_step} />}
      <OverviewMore project={project} recent={recent} checked={checked} />
    </div>
    {(project.stale || !!project.tasks.length) && <section className="pr-section">
      <h3><Workflow aria-hidden />任务 {!project.stale && <small>{project.tasks.length}</small>}</h3>
      {project.live_input && client && !inactive && !project.stale &&
        <TaskControls key={project.id} client={client} project={project} refresh={refresh} />}
      {project.tasks.length
        ? <ProjectTasks tasks={project.tasks} render={bridge?.renderSubtasks} />
        : <p className="pr-muted">{project.stale ? "暂时无法读取任务，请刷新项目。" : "还没有安排任务。"}</p>}
    </section>}
    {!!project.criteria.length && <section className="pr-section">
      <h3><ListChecks aria-hidden />{progress(project) || "验收"}</h3>
      {project.criteria.map((criterion, index) => <div key={index} className="pr-criterion">
        {criterion.verified ? <CircleCheck aria-label="已验收" /> : <Circle aria-label="待验收" />}
        <div>
          <strong><Markdown text={criterion.text} compact="links" /></strong>
          {criterion.evidence
            ? <div className="pr-ref">证据：<Markdown text={criterion.evidence} /></div>
            : <small>暂无证据</small>}
        </div>
      </div>)}
    </section>}
    <ProjectDocument project={project} busy={busy} update={update} />
  </section>;
}

function TaskControls({ client, project, refresh }: { client: ProjectsClient; project: Project; refresh?: () => void }) {
  const [confirm, setConfirm] = useState<{ key: string; request: string }>();
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  return <>{project.tasks.map(item => {
    const task = item as { id: number; attempt: number; status: string };
    if (!task || !Number.isSafeInteger(task.id) || !Number.isSafeInteger(task.attempt) ||
        !["queued", "running", "waiting_approval", "paused_budget"].includes(task.status)) return null;
    const key = task.id + "/" + task.attempt;
    return <div className="pr-line" key={key}>
      {confirm?.key === key ? <>
        <span>停止任务 #{task.id} 当前这次执行？已经完成的操作会保留。</span>
        <button disabled={busy} onClick={async () => {
          setBusy(true);
          try {
            const result = await client.cancelTask(project.id, task.id, task.attempt, confirm.request);
            setNotice(result.ok ? "已提交停止请求。" : result.error || "任务已变化，请核对进度。");
            setConfirm(undefined);
          } catch { setNotice("尚未确认是否已停止，请核对进度。"); }
          finally { setBusy(false); refresh?.(); }
        }}>确认停止</button>
        <button disabled={busy} onClick={() => setConfirm(undefined)}>返回</button>
      </> : <button disabled={busy} onClick={() => {
        setNotice("");
        setConfirm({ key, request: projectRequestId() });
      }}>停止任务 #{task.id}</button>}
    </div>;
  })}{notice && <p role="status">{notice}</p>}</>;
}

function taskText(value: unknown) {
  if (!value || typeof value !== "object") return "任务信息暂不可用";
  const { id, title, status } = value as Record<string, unknown>;
  return [typeof id === "number" && `#${id}`, typeof title === "string" && title,
    typeof status === "string" && taskLabels.get(status)].filter(Boolean).join(" · ") || "任务信息暂不可用";
}

// Don't reset expanded host task cards when polling returns the same JSON.
const ProjectTasks = memo(function ProjectTasks({ tasks, render }: {
  tasks: unknown[];
  render?: HostBridge["renderSubtasks"];
}) {
  const root = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (render && root.current) return render(root.current, tasks);
  }, [tasks, render]);
  return render ? <div ref={root} /> : <ul className="pr-task-text">
    {tasks.map((task, index) => <li key={index}>{taskText(task)}</li>)}
  </ul>;
}, (a, b) => a.render === b.render && JSON.stringify(a.tasks) === JSON.stringify(b.tasks));

// Older handoffs used standalone labels. Format them for display only.
function readable(text: string) {
  if (/^(?:#{1,6} |~~~|\x60\x60\x60|    )/m.test(text)) return text;
  return text.replace(/^(设计约定|关键决策|跟进权限|授权范围|验收标准|来源|参考资料|背景|自动检查验证记录(?:（[^）\n]+）)?)[：:]? *$/gm, "\n## $1\n");
}

function ProjectDocument({ project, busy, update }: Omit<WorkProps, "bridge">) {
  const [edit, setEdit] = useState<{ original: string; text: string }>();
  const [preview, setPreview] = useState(false);
  const changed = edit && edit.original !== project.document;
  const archived = project.status === "archived";
  return <section className="pr-section pr-document">
    <div className="pr-line">
      <h3><FileText aria-hidden />项目文档</h3>
      {!edit && !archived && <button disabled={busy} onClick={() => { setPreview(false); setEdit({
        original: project.document, text: project.document,
      }); }}><Pencil aria-hidden />编辑文档</button>}
    </div>
    {edit ? <>
      {changed && <div className="pr-warn" role="alert">
        文档已更新。请对照最新内容修改草稿，或取消编辑。
        <Markdown text={project.document} />
        <button disabled={busy} onClick={() => setEdit({ ...edit, original: project.document })}>已核对，保留草稿</button>
      </div>}
      <div className="pr-actions">
        <button aria-pressed={!preview} onClick={() => setPreview(false)}>编辑 Markdown</button>
        <button aria-pressed={preview} onClick={() => setPreview(true)}>预览</button>
      </div>
      {preview ? <Markdown text={readable(edit.text)} /> : <textarea className="pr-editor" aria-label="项目文档" disabled={busy} rows={9} value={edit.text}
        placeholder="用 ## 标题、短列表和链接整理项目决策与约束" onChange={event => setEdit({ ...edit, text: event.target.value })} />}
      <div className="pr-actions">
        <button disabled={busy} onClick={() => setEdit(undefined)}>取消编辑</button>
        <button className="pr-primary" disabled={busy || archived || changed || edit.text === project.document}
          onClick={async () => { if (await update({ document: edit.text })) setEdit(undefined); }}>保存文档</button>
      </div>
    </> : project.document
      ? <Markdown text={readable(project.document)} collapsibleCodeThreshold={25} />
      : <p className="pr-muted">暂无文档。</p>}
  </section>;
}
