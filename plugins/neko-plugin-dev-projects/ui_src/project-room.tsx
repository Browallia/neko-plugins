import { useState } from "react";
import { Archive, ArrowLeft, MessageCircle, PanelsTopLeft, Pause, Play, RefreshCw, Sparkles } from "lucide-react";
import { ProjectRequestError, type Project, type ProjectChange, type ProjectsClient } from "./projects-client";
import { errorText, Notice, progress, Status, useRefresh, useSnapshot, type ProjectEvents } from "./project-shared";
import { ProjectChat } from "./project-chat";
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

export function ProjectRoom({ client, id, subscribeEvents, bridge, returnHash, back }: RoomProps) {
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
    if (!project || busy || archived || readError) return false;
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
        <button className="pr-icon" onClick={() => { setError(""); refresh(); }} aria-label="刷新项目">
          <RefreshCw aria-hidden />
        </button>
      </div>
      {project && <div className="pr-actions">
        {bridge?.chat && <button disabled={!!readError} title="带项目引用回主聊，不会自动发送" onClick={askNeko}>
          <Sparkles aria-hidden />问 Neko
        </button>}
        {!archived && <>
          <button disabled={busy || !!readError} onClick={() => update({ action: paused ? "resume" : "pause" })}>
            {paused ? <><Play aria-hidden />恢复</> : <><Pause aria-hidden />暂停</>}
          </button>
          <button disabled={busy || !!readError} onClick={() => setConfirmArchive(project.revision)}>
            <Archive aria-hidden />归档
          </button>
        </>}
      </div>}
      {project && confirmArchive === project.revision && !archived && <div className="pr-confirm">
        归档后，项目将仅供查阅。
        <button onClick={() => setConfirmArchive(undefined)}>取消</button>
        <button className="pr-warn" disabled={busy || !!readError} onClick={() => update({ action: "archive" })}>确认归档</button>
      </div>}
      {readError && <Notice text={project ? `进展可能已过时。${readError}` : readError} retry={refresh} />}
      {error && <Notice text={error} />}
      {!project && !readError && <p role="status">正在读取项目…</p>}
    </header>
    {project && <>
      <div className="pr-switch" role="group" aria-label="查看项目">
        <button aria-pressed={!chat} onClick={() => setChat(false)}><PanelsTopLeft aria-hidden />项目进展</button>
        <button aria-pressed={chat} onClick={() => setChat(true)}><MessageCircle aria-hidden />项目会话</button>
      </div>
      <div className="pr-panes">
        <ProjectWork project={project} bridge={bridge} busy={busy || !!readError} update={update} />
        <ProjectChat project={project} bridge={bridge} client={client} version={version} refresh={refresh}
          selected={chat} />
      </div>
    </>}
  </div>;
}
