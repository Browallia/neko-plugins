import { useEffect, useEffectEvent, useReducer, useRef, useState } from "react";
import { CircleAlert, RefreshCw } from "lucide-react";
import { PROJECT_PLUGIN_ID, projectRequestId, ProjectRequestError, type Project } from "./projects-client";
import type { HostBridge } from "./workbench-bridge";

export type ProjectEvents = HostBridge["events"]["subscribe"];

export function useRefresh(subscribe: ProjectEvents, id?: string) {
  const [version, refresh] = useReducer(n => n + 1, 0);
  useEffect(() => {
    const unsubscribe = subscribe(event => {
      if (event.type === "sync" || (event.type === "plugin_event" && event.plugin_id === PROJECT_PLUGIN_ID &&
        !event.droppable && (id ? event.payload.project_id === id : event.event !== "project_watches"))) refresh();
    });
    const resume = () => { if (!document.hidden) refresh(); };
    document.addEventListener("visibilitychange", resume);
    return () => {
      unsubscribe();
      document.removeEventListener("visibilitychange", resume);
    };
  }, [subscribe, id]);
  return { version, refresh };
}

// Events are hints only. Read the authoritative snapshot, including after reconnects
// and while a background task runs without an open project conversation.
export function useSnapshot<T>(version: number, load: (signal: AbortSignal) => Promise<T>,
  interval: (value?: T) => number, merge?: (current: T, next: T) => T) {
  const [data, setData] = useState<T>();
  const [error, setError] = useState("");
  const read = useEffectEvent(load);
  const delay = useEffectEvent(interval);
  function accept(value: T) {
    setData(current => current !== undefined && merge ? merge(current, value) : value);
  }
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      let next: T | undefined;
      try {
        next = await read(signal);
        if (signal.aborted) return;
        accept(next);
        setError("");
      } catch (e) {
        if (signal.aborted) return;
        setError(errorText(e));
      }
      timer = setTimeout(() => { if (!document.hidden) void poll(); }, delay(next));
    }
    void poll();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [version]);
  return { data, accept, error };
}

// Keep the same key when retrying an uncertain POST, never across successful sends.
export function useSubmission() {
  const pending = useRef<{ text: string; id: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function submit(text: string, send: (id: string) => Promise<void>) {
    if (busy || !text) return;
    if (pending.current?.text !== text) pending.current = { text, id: projectRequestId() };
    setBusy(true);
    setError("");
    try {
      await send(pending.current.id);
      pending.current = null;
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }
  return { busy, error, submit };
}

export function errorText(e: unknown) {
  return e instanceof ProjectRequestError ? e.message : "暂时无法连接，请稍后重试。";
}

export function Notice({ text, retry }: { text: string; retry?: () => void }) {
  return <div role="alert" className="pr-notice">
    <CircleAlert aria-hidden />{text}
    {retry && <button onClick={retry} type="button"><RefreshCw aria-hidden />刷新</button>}
  </div>;
}

const statuses = {
  idle: "本轮结束", running: "进行中", paused: "已暂停", waiting: "等待中", archived: "已归档", failed: "执行失败",
};
export const taskLabels = new Map([
  ["queued", "排队中"], ["running", "进行中"], ["waiting_approval", "待确认"], ["paused_budget", "已暂停"],
  ["done", "已完成"], ["failed", "未完成"], ["cancelled", "已停止"], ["blocked", "受阻"],
  ["partial", "部分完成"], ["waiting_auth", "等待授权"],
]);
export function Status({ project }: { project: Project }) {
  return <span className="pr-status" data-status={project.status}>
    {project.status === "idle" && project.watch_status ? project.watch_status : statuses[project.status]}
  </span>;
}

export function progress({ criteria }: Project) {
  return criteria.length ? `验收 ${criteria.filter(c => c.verified).length}/${criteria.length}` : "";
}

export function Timestamp({ value, compact }: { value: string; compact?: boolean }) {
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return null;
  return <time dateTime={value} title={date.toLocaleString("zh-CN")}>
    {compact && date.toDateString() === new Date().toDateString()
      ? date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })
      : date.toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" })}
  </time>;
}
