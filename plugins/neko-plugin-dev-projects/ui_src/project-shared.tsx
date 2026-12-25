import { useCallback, useEffect, useEffectEvent, useId, useReducer, useState, type ReactNode } from "react";
import { CircleAlert, RefreshCw } from "lucide-react";
import type { DecisionOption, SubscribeEvents } from "./host-types";
import {
  PROJECT_PLUGIN_ID, ProjectRequestError, type GateResolution, type ProjectEvent, type ProjectGate,
  type ProjectRoomDetail, type ProjectsClient, type SlotPulse,
} from "./projects-client";
import { DecisionCard, DialogClose, ModalDialog, SheetHandle } from "@neko/host-ui";

export type ProjectEvents = SubscribeEvents;

export function useProjectEvents(subscribe: ProjectEvents, onEvent: (event: ProjectEvent | { type: "sync" }) => void) {
  const receive = useEffectEvent(onEvent);
  useEffect(() => subscribe(event => {
    if (event.type === "sync") return receive({ type: "sync" });
    if (event.type !== "plugin_event" || event.plugin_id !== PROJECT_PLUGIN_ID) return;
    const { event: type, payload } = event;
    if (!payload || typeof payload.project_id !== "string" || (payload.type && payload.type !== type)) return;
    if (type === "project_updated" || type === "project_turn_started" ||
        type === "project_message_delta" || type === "project_turn_done") {
      receive({ ...payload, type } as ProjectEvent);
    }
  }), [subscribe]);
}

export function errorText(error: unknown) {
  return error instanceof Error ? error.message : "请求失败，请重试";
}

export function Notice({ text, retry }: { text: string; retry?: () => void }) {
  return <div role="alert" className="pr-notice">
    <CircleAlert aria-hidden />{text}
    {retry && <button onClick={retry} type="button"><RefreshCw aria-hidden />刷新</button>}
  </div>;
}

export function ProjectSheet({ title, close, children }: { title: string; close: () => void; children: ReactNode }) {
  return <ModalDialog className="pr-sheet" sheet onDismiss={close} aria-label={title}>
    <header data-sheet-header><SheetHandle /><h2>{title}</h2><DialogClose /></header>
    <div className="pr-sheet-body">{children}</div>
  </ModalDialog>;
}

const stages = new Map([
  ["waiting", "等待开始"], ["running", "工作进行中"], ["coding", "编码阶段"],
  ["planning", "规划阶段"], ["review", "审阅阶段"], ["quiescent", "本轮已结束"],
  ["blocked", "遇到阻碍"], ["escalated", "需要协助"], ["planned", "已安排"], ["accepted", "已验收"],
  ["integrated", "已合并"], ["superseded", "已被替换"], ["retired", "已退出"],
]);
const activities = new Map([
  ["waiting", "等待中"], ["running", "忙碌"], ["active", "忙碌"],
  ["quiescent", "空闲"], ["failed", "执行失败"],
]);

export function slotStageLabel(stage: string) {
  return stages.get(stage) ?? "阶段未知";
}

export function slotActivityLabel(activity: string) {
  return activities.get(activity) ?? "状态未知";
}

export function Pulse({ slot }: { slot: SlotPulse }) {
  return <span className="pr-pulse" data-activity={slot.activity} title={`${slotStageLabel(slot.stage)} · ${slotActivityLabel(slot.activity)}`}>
    <span aria-hidden />@{slot.handle}<span className="pr-sr"> {slotActivityLabel(slot.activity)}</span>
  </span>;
}

export function SlotRepoBadge({ repo, projectRepo }: { repo?: string | null; projectRepo: string }) {
  const path = repo?.replace(/\/+$/, "");
  if (!path || path === projectRepo.replace(/\/+$/, "")) return null;
  const name = path.slice(path.lastIndexOf("/") + 1);
  return <span className="pr-repo" title={name}>{name}</span>;
}

export function GateCard({ gate, revision, busy, resolve, ask }: {
  gate: ProjectGate;
  revision: number;
  busy: boolean;
  resolve: (resolution: GateResolution) => void;
  ask?: ReactNode;
}) {
  const turnId = useId();
  const [note, setNote] = useState("");
  // Namespace server option IDs separately from the two built-in actions.
  const options: DecisionOption[] = gate.options.map(option => ({
    id: "option:" + option.id,
    label: "批准" + option.label,
    description: option.summary,
    recommended: option.id === gate.recommended_option_id,
  }));
  if (!options.length) options.push({ id: "approve", label: "批准" });
  options.push({ id: "changes", label: "要求修改" });

  return <div className="pr-gate">
    <div className="pr-gate-head"><strong>待拍板 · {gate.title} · v{revision}</strong>{ask}</div>
    <textarea rows={1} aria-label="补充说明" placeholder="补充说明（可选）"
      value={note} disabled={busy} onChange={e => setNote(e.target.value)} />
    <DecisionCard turnId={turnId} disabled={busy} decision={{
      version: revision, title: gate.title, status: "pending", allow_custom: false, allow_delegate: false,
      questions: [{ id: gate.id, prompt: gate.question || "请选择", options }],
    }} onSubmit={(_, reply) => {
      const choice = reply.answers[0]?.option_id;
      if (busy || !choice) return;
      resolve({
        id: gate.id,
        status: choice === "changes" ? "changes_requested" : "approved",
        ...(choice.startsWith("option:") && { option_id: choice.slice("option:".length) }),
        ...(note.trim() && { resolution_text: note.trim() }),
      });
    }} />
  </div>;
}

export function useProjectDetail(client: ProjectsClient, id: string, revision: number, scanOnOpen = false) {
  const [room, setRoom] = useState<ProjectRoomDetail>();
  const [error, setError] = useState("");
  const [actionError, setActionError] = useState("");
  const [busy, setBusy] = useState(false);
  const [refreshing, setRefreshing] = useState(true);
  const [version, reload] = useReducer(v => v + 1, 0);
  const [manualScan, requestScan] = useReducer(v => v + 1, 0);
  function refresh() {
    setActionError("");
    requestScan();
  }
  const accept = useCallback((next: ProjectRoomDetail) => {
    setRoom(prev => {
      if (prev && (prev.state.revision > next.state.revision ||
          (prev.state.revision === next.state.revision && prev.summary.updated_at > next.summary.updated_at))) return prev;
      return next;
    });
    setError("");
    setRefreshing(false);
  }, []);

  const read = useCallback((refresh: boolean) => {
    const controller = new AbortController();
    const { signal } = controller;
    client.detail(id, signal, refresh).then(next => {
      if (!signal.aborted) accept(next);
    }, e => {
      if (!signal.aborted) setError(errorText(e));
    });
    return () => controller.abort();
  }, [client, id, accept]);

  // Server events (including Git scan updates) only read the snapshot.
  useEffect(() => read(false), [read, revision, version]);

  // Scan once after the room renders. Manual refresh supersedes that scan.
  const scan = manualScan > 0 || (scanOnOpen && !!room);
  useEffect(() => {
    if (scan) return read(true);
  }, [read, scan, manualScan]);

  async function mutate(write: () => Promise<ProjectRoomDetail>, onChange?: () => void) {
    if (busy) return;
    setBusy(true);
    setActionError("");
    try {
      accept(await write());
    } catch (e) {
      setActionError(errorText(e));
      if (e instanceof ProjectRequestError && e.current) accept(e.current);
      else {
        setRefreshing(true);
        reload();
      }
    } finally {
      setBusy(false);
      onChange?.();
    }
  }

  const behind = !!room && room.state.revision < revision;
  const stale = refreshing || behind;
  function resolveGate(resolve_gate: GateResolution, onChange?: () => void) {
    if (room && !stale) void mutate(() => client.update(id, { expected_revision: room.state.revision, resolve_gate }), onChange);
  }

  return {
    room, busy, stale, refresh, reload, mutate, resolveGate,
    error: error || actionError || (behind && !refreshing ? "项目详情版本落后，请刷新后再拍板" : ""),
  };
}
