import type { HostBridge, PluginRequest } from "./workbench-bridge";

export function codexSessionId(input: string, inMessage = false) {
  const text = input.trim().toLowerCase();
  const ids = text.match(/\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b/g);
  if (ids?.length !== 1) return "";
  const id = ids[0];
  return inMessage || text === id || text === "codex://threads/" + id ? id : "";
}

export const PROJECT_PLUGIN_ID = "neko-plugin-dev-projects";
export type ProjectApi = HostBridge["api"]["fetch"];
export type Watch = {
  ref_key: string;
  title: string;
  last_state: string;
  last_ci_status?: string;
  last_unmergeable?: number;
  intent?: string;
  mode?: "once" | "continuous";
  parent_ref_key?: string;
  enabled?: boolean;
  checked_at?: string;
  check_failed?: boolean;
};
export type Project = {
  active?: { owner_route?: TurnRoute; message_id: number; started_at: string; title: string; detail?: string; preview?: string } | null;
  queued?: number;
  watch_status?: string | null;
  monitoring?: { automatic?: boolean; interval?: number; items: Watch[]; total: number };
  id: string;
  title: string;
  goal: string;
  revision: number;
  status: "idle" | "running" | "paused" | "waiting" | "archived" | "failed";
  summary: string;
  next_step: string;
  blocker: string;
  document: string;
  tracks: { title: string; note: string; refs: string[]; task_ids: number[] }[];
  criteria: { text: string; evidence: string; verified: boolean }[];
  tasks: unknown[];
  session_picker?: boolean;
  budget_paused?: boolean;
  checks?: { message_id: number; label: string; location: string; message: string; created_at?: string }[];
  updated_at: string;
  archived_at?: string;
  workdirs?: string[];
  codex_sessions?: string[];
  codex_access_denied?: boolean;
  stale?: boolean;
};
export type OwnerModel = { provider: string; model: string; effort?: string };
export type TurnRoute = OwnerModel & { mode: "global" | "project"; route_revision: number; failure_kind?: "quota_exhausted" | "login_required" | "model_unavailable" | "temporary" };
export type OwnerRoute = {
  revision: number;
  override: OwnerModel | null;
  global_default: OwnerModel | null;
  global_availability: "available" | "unavailable" | "unknown";
  items: (OwnerModel & { efforts?: string[] })[];
  effective_effort?: string | null;
  error?: string;
};

export type ProjectMessage = {
  owner_route?: TurnRoute;
  initial?: boolean;
  task_receipt?: boolean;
  retry_text?: string;
  changes?: { ref: string; kind?: string; text: string }[];
  id: number | string;
  role: "user" | "assistant" | "system";
  text: string;
  status: string;
  created_at: string;
};
export type ProjectChange = { action: "pause" | "resume" | "archive" | "unarchive" } | { document: string } | { workdirs: string[] } | { codex_sessions: string[] };

export class ProjectRequestError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

function validId(value: string) {
  return !!value && value !== "." && !value.includes("..") && !/[\s/\\%?#:;\p{Cc}]/u.test(value);
}

function pathFor(id: string) {
  if (!validId(id)) throw Error("项目链接无效");
  return "/" + encodeURIComponent(id);
}

export function projectHash(id: string, root = "#projects") {
  return root + pathFor(id);
}

export function parseProjectHash(hash: string, root = "#projects") {
  if (!hash.startsWith(root + "/")) return;
  try {
    const id = decodeURIComponent(hash.slice(root.length + 1).split("?", 1)[0]);
    if (validId(id)) return id;
  } catch {
    // An incomplete escape in a pasted link must not break the workspace.
  }
}

export type SessionItem = { id: string; title: string; workdir: string; updated_at: number };
type SessionPage = { items: SessionItem[]; next_offset: number | null };
type SessionPreview = { messages: { role: string; text: string; truncated?: boolean }[] };

export function createProjectsClient(api: ProjectApi) {
  async function request<T>(path: string, options?: PluginRequest): Promise<T> {
    const response = await api(`plugins/${PROJECT_PLUGIN_ID}/api/projects` + path, options);
    if (!response.ok) {
      const failure = await response.json().catch(() => null);
      const detail = failure?.detail;
      const reason = typeof detail === "string" ? detail : detail?.message;
      throw new ProjectRequestError(response.status, typeof reason === "string" && reason
        ? reason : "暂时无法完成请求，请重试。");
    }
    if (response.status === 204) return undefined as T;
    return response.json();
  }
  function write<T>(path: string, body: object, method = "POST", interaction: Pick<PluginRequest, "userInput" | "userAction"> = {}) {
    return request<T>(path, { method, ...interaction, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  }
  return {
    list: (signal: AbortSignal) => request<{ items: Project[]; session_picker?: boolean }>("", { signal }),
    create: (goal: string, request_id: string, workdirs: string[] = [], document = "") =>
      write<Project>("", { goal, request_id, ...(document ? { document } : {}), ...(workdirs.length ? { workdirs } : {}) }),
    choices: (userAction: Event, query: string, project_id?: string, offset = 0) =>
      write<SessionPage>("/session-choices", { query, project_id, offset, request_id: projectRequestId() }, "POST", { userAction }),
    preview: (userAction: Event, preview: string) =>
      write<SessionPreview>("/session-choices", { preview, request_id: projectRequestId() }, "POST", { userAction }),
    fromSession: (userAction: Event, session_id: string, goal: string, request_id: string, workdirs: string[], document: string) =>
      write<Project>("/from-session", { session_id, goal, request_id, workdirs, document }, "POST", { userAction }),
    history: (id: string, session: string, signal: AbortSignal, before?: number) =>
      request<{ messages: { role: string; text: string; truncated: boolean }[]; next_before?: number }>(
        pathFor(id) + "?codex_session_id=" + encodeURIComponent(session) + (before ? "&before=" + before : ""), { signal }),
    ownerRoute: (id: string, signal: AbortSignal) =>
      request<OwnerRoute>(pathFor(id) + "/owner-route", { signal }),
    setOwnerRoute: (id: string, expected_revision: number, route: OwnerModel | null) =>
      write<OwnerRoute>(pathFor(id) + "/owner-route", { expected_revision, route }, "PATCH"),
    detail: (id: string, signal: AbortSignal) => request<Project>(pathFor(id), { signal }),
    archiveBatch: (items: { project_id: string; expected_revision: number }[]) =>
      write<{ archived: string[]; skipped: { project_id: string; reason: string; message: string }[] }>("/archive", { items }),
    update(id: string, expected_revision: number, change: ProjectChange) {
      if (!Number.isSafeInteger(expected_revision) || expected_revision < 1) throw Error("无法读取项目版本，请刷新。");
      return write<Project>(pathFor(id), { expected_revision, ...change }, "PATCH");
    },
    review: (id: string, messageId: number) =>
      write<{ reviewed: boolean }>(pathFor(id) + "/messages/" + messageId + "/review", {}),
    stop: (id: string, messageId: number) =>
      write<{ stopping: boolean }>(pathFor(id) + "/messages/" + messageId + "/stop", {}),
    messages(id: string, signal: AbortSignal, before?: number, after?: number) {
      const query = before ? "?before=" + before : after ? "?after=" + after : "";
      return request<{ items: ProjectMessage[]; has_more?: boolean }>(pathFor(id) + "/messages" + query, { signal });
    },
    send: (id: string, text: string, request_id: string, userInput?: PluginRequest["userInput"]) =>
      write<unknown>(pathFor(id) + "/messages", { request_id, text }, "POST", userInput ? { userInput } : {}),
  };
}
export type ProjectsClient = ReturnType<typeof createProjectsClient>;

// randomUUID is unavailable over plain HTTP on a LAN.
export function projectRequestId(): string {
  if (crypto.randomUUID) return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  return Array.from(bytes, (byte, i) => ([4, 6, 8, 10].includes(i) ? "-" : "") + byte.toString(16).padStart(2, "0")).join("");
}

const draftKey = (id: string) => "neko.projects.draft." + id;
export async function readProjectDraft(id: string, storage?: HostBridge["storage"]): Promise<string> {
  const key = draftKey(id);
  return (storage ? await storage.get(key) : localStorage.getItem(key)) ?? "";
}
export async function saveProjectDraft(id: string, text: string, storage?: HostBridge["storage"]): Promise<void> {
  const key = draftKey(id);
  if (storage) {
    if (text) await storage.set(key, text);
    else await storage.remove(key);
  } else if (text) localStorage.setItem(key, text);
  else localStorage.removeItem(key);
}
