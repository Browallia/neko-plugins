import { memo, useEffect, useRef, useState } from "react";
import { Circle, CircleCheck, FileText, GitBranch, ListChecks, Pencil, Target, Workflow } from "lucide-react";
import { Markdown } from "@neko/host-ui";
import type { Project, ProjectChange } from "./projects-client";
import { progress, taskLabels, Timestamp } from "./project-shared";
import { Tracks } from "./project-git";
import type { HostBridge } from "./workbench-bridge";

type WorkProps = {
  project: Project;
  bridge?: HostBridge;
  busy: boolean;
  update: (change: ProjectChange) => Promise<boolean>;
};

export function ProjectWork({ project, bridge, busy, update }: WorkProps) {
  return <section className="pr-work" aria-label="项目进展">
    <div className="pr-section pr-overview">
      <div className="pr-line">
        <h3><Target aria-hidden />目标</h3><Timestamp value={project.updated_at} />
      </div>
      {project.goal.length > 160 ? <>
        <p>{project.goal.split(/(?<=[。！？])|\n/)[0].slice(0, 150)}…</p>
        <details><summary>查看完整目标</summary><Markdown text={project.goal} /></details>
      </> : <p>{project.goal}</p>}
      {project.stale && <p className="pr-warn">进展可能已过时，请向负责人核实。</p>}
      {project.blocker && <p className="pr-blocker"><strong>受阻</strong>{project.blocker}</p>}
      {project.summary && <p><strong>进展</strong>{project.summary}</p>}
      {project.next_step && <p><strong>下一步</strong>{project.next_step}</p>}
    </div>
    {(!!project.tracks.length || !!project.monitoring?.items.length) && <section className="pr-section">
      <h3><GitBranch aria-hidden />工作主线</h3>
      <Tracks project={project} />
    </section>}
    {(project.stale || !!project.tasks.length) && <section className="pr-section">
      <h3><Workflow aria-hidden />任务 {!project.stale && <small>{project.tasks.length}</small>}</h3>
      {project.tasks.length
        ? <ProjectTasks tasks={project.tasks} render={bridge?.renderSubtasks} />
        : <p className="pr-muted">{project.stale ? "暂时无法读取任务，请刷新项目。" : "还没有安排任务。"}</p>}
    </section>}
    {!!project.criteria.length && <section className="pr-section">
      <h3><ListChecks aria-hidden />{progress(project) || "验收"}</h3>
      {project.criteria.map((criterion, index) => <div key={index} className="pr-criterion">
        {criterion.verified ? <CircleCheck aria-label="已验收" /> : <Circle aria-label="待验收" />}
        <div>
          <strong>{criterion.text}</strong>
          {criterion.evidence
            ? <div className="pr-ref">证据：<Markdown text={criterion.evidence} /></div>
            : <small>暂无证据</small>}
        </div>
      </div>)}
    </section>}
    <ProjectDocument project={project} busy={busy} update={update} />
  </section>;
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
