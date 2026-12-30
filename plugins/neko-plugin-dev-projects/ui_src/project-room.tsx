import { useEffect, useState } from "react";
import { Archive, ArchiveRestore, ArrowLeft, Ellipsis, FolderOpen, MessagesSquare, MessageCircle, PanelsTopLeft, Pause, Play, RefreshCw, Sparkles } from "lucide-react";
import { DialogClose, ModalDialog, SheetHandle } from "@neko/host-ui";
import { PROJECT_PLUGIN_ID, ProjectRequestError, type Project, type ProjectChange, type ProjectMessage, type ProjectsClient } from "./projects-client";
import { errorText, Notice, progress, Status, Timestamp, useRefresh, useSnapshot, type ProjectEvents } from "./project-shared";
import { DirectoryDialog } from "./project-directories";
import { ProjectChat } from "./project-chat";
import { CodexDialog } from "./project-sources";
import { ProjectWork } from "./project-work";
import type { HostBridge } from "./workbench-bridge";

type RoomProps = {
  client: ProjectsClient;
  id: string;
  subscribeEvents: ProjectEvents;
  bridge?: HostBridge;
  returnHash: string;
  back: () => void;
};

function contextLine(value: string, limit: number) {
  return value.replace(/[\s\p{Cc}\p{Bidi_Control}]+/gu, " ").trim().slice(0, limit);
}

function projectContext(p: Project) {
  return [
    p.stale && "进展可能已过时",
    progress(p),
    p.blocker && "受阻：" + contextLine(p.blocker, 70),
    contextLine(p.summary || p.goal, 100),
    p.next_step && "下一步：" + contextLine(p.next_step, 70),
  ].filter(Boolean).join(" · ");
}

function Activity({ project, subscribe }: { project: Project; subscribe: ProjectEvents }) {
  const active = project.active;
  const [step, setStep] = useState<{ id: number; title: string }>();
  const [offline, setOffline] = useState(false);
  useEffect(() => subscribe(event => {
    if (event.type === "offline" || event.type === "server_restarting" || event.type === "sync") {
      setOffline(event.type !== "sync");
      setStep(undefined);
      return;
    }
    if (event.type !== "plugin_event" || event.plugin_id !== PROJECT_PLUGIN_ID || event.event !== "project_progress") return;
    const { project_id, message_id, title } = event.payload;
    if (project_id === project.id && active && message_id === active.message_id && typeof title === "string")
      setStep({ id: active.message_id, title: title.slice(0, 160) });
  }), [subscribe, project.id, active?.message_id]);
  if (project.status === "archived") return <div className="pr-activity" role="status">
    项目已归档，仅供查阅{project.archived_at && <> · 归档于 <Timestamp value={project.archived_at} /></>}
  </div>;
  if (offline) return <div className="pr-activity pr-warn" role="status">连接已中断，进展可能已过时。</div>;
  const tasks = project.tasks as { status: string; delivery_status?: string }[];
  const count = (...states: string[]) => tasks.filter(t => states.includes(t.status) ||
    states.includes(t.delivery_status || "")).length;
  const running = count("running");
  const approval = count("waiting_approval");
  const authorization = count("waiting_auth");
  const budget = count("paused_budget");
  const queued = count("queued");
  const paused = project.status === "paused";
  const live = active && !paused && project.status === "running";
  const title = live && (step?.id === active.message_id ? step.title : active.title);
  const parts = [
    paused && "负责人已暂停",
    project.status === "failed" && "本轮处理失败，请查看项目会话",
    live && "负责人正在处理",
    project.waiting_for_check && (project.checks?.length
      ? "上次操作的结果不确定，核对后可继续" : "正在等待上次操作结束，消息已保留"),
    !!project.queued && project.queued + " 条消息排队中",
    running && running + " 个任务执行中",
    queued && queued + " 个任务排队中",
    approval && approval + " 个任务等待确认",
    authorization && authorization + " 个任务等待授权",
    budget && budget + " 个任务因预算不足暂停",
    project.stale && "任务状态暂不可用",
    project.blocker && "有事项需要你确认",
  ].filter(Boolean);
  if (!paused && project.status !== "idle" && project.watch_status) parts.push(project.watch_status);
  if (!parts.length && !project.watch_status && project.status === "idle") parts.push("本轮已结束，等待新消息");
  if (!parts.length) return null;
  return <div className="pr-activity" role="status">
    <strong>{parts.join(" · ")}</strong>
    {title && <span title={title}>{title}</span>}
  </div>;
}

export function ProjectRoom({ client, id, subscribeEvents, bridge, returnHash, back }: RoomProps) {
  const [actions, setActions] = useState(false);
  const [reviewId, setReviewId] = useState<string>();
  const [sources, setSources] = useState<string>();
  const [directories, setDirectories] = useState(false);
  const [recent, setRecent] = useState<ProjectMessage[]>([]);
  const [chat, setChat] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [confirmArchive, setConfirmArchive] = useState<number>();
  const { version, refresh } = useRefresh(subscribeEvents, id);
  const { data: project, accept, error: readError } = useSnapshot(version, signal => client.detail(id, signal),
    p => p?.status === "running" ? 3500 : 15000, (current, next) => {
      if (current.revision !== next.revision) return current.revision > next.revision ? current : next;
      return current.updated_at > next.updated_at ? current : next;
    });
  const archived = project?.status === "archived";
  const paused = project?.status === "paused";

  async function update(change: ProjectChange) {
    if (!project || busy || readError) return false;
    if (archived && !("action" in change && change.action === "unarchive")) return false;
    setBusy(true);
    setError("");
    setConfirmArchive(undefined);
    try {
      accept(await client.update(id, project.revision, change));
      return true;
    } catch (e) {
      setError(e instanceof ProjectRequestError && e.status === 409
        ? "项目有新变化，未保存本次操作。请核对最新内容后重试。" : errorText(e));
      return false;
    } finally {
      refresh();
      setBusy(false);
    }
  }

  const check = project?.checks?.find(item => item.operation_id === reviewId);
  async function review() {
    if (!check || busy || readError || archived) return;
    setBusy(true);
    setError("");
    try {
      await client.review(id, check.execution_id, check.operation_id);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setReviewId(undefined);
      refresh();
      setBusy(false);
    }
  }

  async function askNeko() {
    if (!bridge || !project) return;
    setError("");
    try {
      await bridge.chat.compose({
        mode: "preserve",
        text: "帮我梳理这个项目的进度和下一步。",
        quote: {
          label: "项目：" + contextLine(project.title || project.goal, 70),
          summary: projectContext(project),
          entity_ref: "project:" + id,
          deep_link: returnHash,
        },
      });
    } catch {
      setError("无法带回主聊草稿，请重试。");
    }
  }

  return <div className="pr-root pr-room" data-pane={chat ? "chat" : "work"}>
    <header className="pr-head">
      <div className="pr-line">
        <button className="pr-icon" onClick={back} aria-label="返回项目列表"><ArrowLeft aria-hidden /></button>
        <h2 title={project?.title}>{project?.title || project?.goal || "项目"}</h2>
        {project && <Status project={project} />}
        {project && <button className="pr-icon" aria-label="更多项目操作" aria-haspopup="dialog"
          onClick={() => setActions(true)}><Ellipsis aria-hidden /></button>}
      </div>
      {project && confirmArchive === project.revision && !archived && <div className="pr-confirm">
        <span>归档后，项目将移入「已归档」，仅供查阅。
          {(!!project.queued || project.status === "running") && "未处理的消息将不再回复。"}
          {(!!project.queued || project.status === "running" || project.tasks.some(task => {
            const { status, delivery_status } = task as { status: string; delivery_status?: string };
            return [status, delivery_status].some(s => s === "queued" || s === "running");
          })) && "已派发的后台任务不会自动停止。"}
          {project.watch_status && "将停止关注关联的 Git 动态。"}
        </span>
        <button onClick={() => setConfirmArchive(undefined)}>取消</button>
        <button className="pr-warn" disabled={busy || !!readError} onClick={() => update({ action: "archive" })}>确认归档</button>
      </div>}
      {project && !readError && <Activity project={project} subscribe={subscribeEvents} />}
      {!readError && !archived && !!project?.checks?.length &&
        <button disabled={busy} onClick={() => setReviewId(project.checks?.[0]?.operation_id)}>核对操作</button>}
      {readError && <Notice text={project ? `进展可能已过时。${readError}` : readError} retry={refresh} />}
      {error && <Notice text={error} />}
      {!project && !readError && <p role="status">正在读取项目…</p>}
    </header>
    {project && <>
      {check && !archived && <ModalDialog sheet className="pr-sheet pr-action-sheet" aria-label="核对操作"
        onDismiss={() => setReviewId(undefined)}>
        <header data-sheet-header><SheetHandle /><h2>核对操作</h2><DialogClose /></header>
        <div className="pr-options">
          <strong>{check.label}</strong>
          {check.created_at && <Timestamp value={check.created_at} />}
          {check.message && <p>相关消息「{check.message}」</p>}
          <p>请先查看{check.location}，确认实际变化。
            核对后不会重试这次操作，也不会把它记为成功。{paused ? "项目会保持暂停。" : "负责人将继续处理排队的消息。"}</p>
          <button onClick={() => setReviewId(undefined)}>稍后核对</button>
          <button disabled={busy || !!readError} onClick={review}>{paused ? "已核对" : "已核对并继续"}</button>
        </div>
      </ModalDialog>}
      {actions && <ModalDialog sheet className="pr-sheet pr-action-sheet" aria-label="项目操作" onDismiss={() => setActions(false)}>
        <header data-sheet-header><SheetHandle /><h2>项目操作</h2><DialogClose /></header>
        <div className="pr-options">
          <strong>{project.title || project.goal}</strong>
          <button onClick={() => { setActions(false); setError(""); refresh(); }}>
            <RefreshCw aria-hidden />刷新项目
          </button>
          {bridge?.chat && <button disabled={!!readError} title="带项目引用回主会话，不会自动发送"
            onClick={() => { setActions(false); void askNeko(); }}>
            <Sparkles aria-hidden />问 Neko
          </button>}
          {!archived && <button disabled={busy || !!readError} onClick={() => {
            setActions(false); setError(""); setDirectories(true);
          }}><FolderOpen aria-hidden />工作目录{project.workdirs?.length ? " · " + project.workdirs.length : ""}</button>}
          <button disabled={busy || !!readError} onClick={() => { setActions(false); setError(""); setSources(""); }}>
            <MessagesSquare aria-hidden />Codex 会话{project.codex_sessions?.length ? " · " + project.codex_sessions.length : ""}
          </button>
          {archived ? <>
            <button disabled={busy || !!readError} className="pr-separate" onClick={() => {
              setActions(false); void update({ action: "unarchive" });
            }}><ArchiveRestore aria-hidden />恢复项目</button>
            <small className="pr-muted">恢复后可继续对话和编辑文档。旧消息不会重新处理，Git 关注需重新添加。</small>
          </> : <>
            <button disabled={busy || !!readError} className="pr-separate" onClick={() => {
              setActions(false); void update({ action: paused ? "resume" : "pause" });
            }}>{paused ? <><Play aria-hidden />恢复</> : <><Pause aria-hidden />暂停</>}</button>
            <button disabled={busy || !!readError} onClick={() => { setActions(false); setConfirmArchive(project.revision); }}>
              <Archive aria-hidden />归档
            </button>
          </>}
        </div>
      </ModalDialog>}
      {sources !== undefined && !readError && <CodexDialog key={project.id} initial={sources} client={client} project={project} busy={busy || !!readError} error={error}
        update={update} close={() => setSources(undefined)} />}
      {directories && !archived && <DirectoryDialog project={project} busy={busy || !!readError} error={error}
        update={update} close={() => setDirectories(false)} />}
      <div className="pr-switch" role="group" aria-label="查看项目">
        <button aria-pressed={!chat} onClick={() => setChat(false)}><PanelsTopLeft aria-hidden />项目进展</button>
        <button aria-pressed={chat} onClick={() => setChat(true)}><MessageCircle aria-hidden />项目会话</button>
      </div>
      <div className="pr-panes">
        <ProjectWork client={client} refresh={refresh} recent={recent} project={project} bridge={bridge} busy={busy || !!readError} update={update} />
        <ProjectChat onRecent={setRecent} project={project} bridge={bridge} client={client} version={version} refresh={refresh}
          subscribe={subscribeEvents} selected={chat} linkSession={setSources} />
      </div>
    </>}
  </div>;
}
