import type { Quote } from "./host-types";
import type { HostBridge, PluginRequest } from "./workbench-bridge";

export const PROJECT_PLUGIN_ID = "neko-plugin-dev-projects";

export type ProjectLifecycle = "needs_you" | "exception" | "active" | "idle" | "archived";
export type SlotPulse = { slot_id: string; handle: string; stage: string; activity: string };
export type ProjectSummary = {
  id: string;
  slug: string;
  title: string;
  repo_path: string;
  repo_name: string;
  default_branch: string;
  integration_branch: string | null;
  lifecycle: ProjectLifecycle;
  archived_at: string | null;
  anchor_thread_id: string | null;
  anchor_provider: string;
  anchor_model: string;
  revision: number;
  attention_summary: string | null;
  criteria_progress: { verified: number; total: number };
  slot_pulse: SlotPulse[];
  updated_at: string;
};

export type CodexImportCandidate = {
  squad_id: string;
  kind?: "squad" | "thread";
  title: string;
  repo_path: string;
  repo_name: string;
  anchor_thread_id: string;
  revision: number;
  slot_count: number;
  live_in_codex: boolean;
  already_imported: boolean;
  updated_at: string;
  pinned?: boolean;
  section_name?: string | null;
};
export type CodexImportPayload = {
  squad_ids?: string[];
  thread_ids?: string[];
  only_live?: boolean;
  include_archived_as_archived?: boolean;
};
export type CodexImportResult = {
  imported_count: number;
  updated_count: number;
  project_ids: string[];
  items: ProjectSummary[];
};

type Criterion = {
  id: string;
  text: string;
  detail?: string | null;
  verification_kind?: "merge" | "test" | "e2e" | "manual";
  evidence?: string | null;
};
type Blocker = { id: string; slot_id: string | null; summary: string; created_at: string };
export type GateResolution = {
  id: string;
  status: "approved" | "changes_requested";
  option_id?: string | null;
  resolution_text?: string;
};
export type ProjectGate = {
  id: string;
  kind: string;
  title: string;
  question: string;
  status: "open" | GateResolution["status"];
  recommended_option_id: string | null;
  options: { id: string; label: string; summary: string }[];
  resolution_text: string | null;
  opened_at: string;
  resolved_at: string | null;
};
export type ProjectTrack = {
  id: string;
  title: string;
  status: "planned" | "active" | "blocked" | "done";
  depends_on: string[];
  refs: string[];
  slot_ids: string[];
  note?: string | null;
};
export type ForgeWatchItem = {
  ref_key: string;
  target_id: string;
  forge: string;
  host: string;
  repo: string;
  kind: "issue" | "mr";
  iid: number;
  title: string;
  last_state: string;
  last_head_sha: string;
  last_ci_status: string;
  last_unmergeable: number;
  auto_discovered: number;
  updated_at: string;
};
export type ProjectLiveStatus = {
  status: "running" | "idle" | "failed";
  thread_id?: string;
  turn_id?: string;
  started_at?: number | null;
  updated_at?: number | null;
  step_count?: number;
  current_step?: ProjectActivity | null;
  recent_steps?: ProjectActivity[];
};

export type ProjectState = {
  revision: number;
  intent: string;
  invariants: string[];
  contracts: string[];
  criteria: (Criterion & { verified_by: string | null; verified_at: string | null })[];
  tracks?: ProjectTrack[];
  active_gate: ProjectGate | null;
  open_blockers: Blocker[];
};
type Workspace = "worktree" | "shared" | "scratch";
export type SlotView = SlotPulse & {
  repo_path?: string | null;
  integration_branch?: string | null;
  continuity: "stateful" | "clean";
  task_mode?: "execute" | "review" | "design" | "research";
  inputs?: string[];
  share_node_modules?: boolean;
  read_only: boolean;
  workspace: Workspace;
  branch: string | null;
  worktree_path: string | null;
  touches: string[];
  forbid: string[];
  goal: string;
  criteria_ids: string[];
  thread_id: string | null;
  provider: string;
  model: string;
  sidebar_hidden: boolean;
  receipt_status: string | null;
  receipt_summary: string | null;
  verification?: string[];
  assumptions?: string[];
  deliverables?: { kind: string; label: string; target?: string; detail?: string }[];
  changed_files: { path: string; status: string; additions: number; deletions: number }[];
  outside_touches: string[];
  forbid_violations: string[];
  dirty_count: number;
  updated_at: string;
};
export type ProjectRoomDetail = { summary: ProjectSummary; state: ProjectState; slots: SlotView[] };
export type ProjectCreate = {
  title: string;
  repo_path: string;
  slug?: string;
  default_branch?: string;
  intent?: string;
  invariants?: string[];
  contracts?: string[];
  criteria?: Criterion[];
  anchor_provider?: string;
  anchor_model?: string;
};
export type ProjectUpdate = {
  expected_revision: number;
  patch?: Partial<Pick<ProjectCreate, "title" | "intent" | "invariants" | "contracts" | "criteria">> & {
    tracks?: ProjectTrack[];
    active_gate?: Pick<ProjectGate, "id" | "kind" | "title" | "question" | "recommended_option_id" | "options"> & { status: "open" } | null;
    open_blockers?: Blocker[];
  };
  resolve_gate?: GateResolution;
  archive?: boolean;
  accept_slots?: string[];
  verify_criteria?: string[];
  retire_slots?: string[];
};
export type SlotTask = Pick<SlotView, "slot_id"> & Partial<Pick<SlotView,
  "handle" | "goal" | "criteria_ids" | "continuity" | "read_only" | "workspace" | "touches" |
  "task_mode" | "inputs" | "share_node_modules" |
  "repo_path" | "integration_branch" | "worktree_path" | "branch" |
  "forbid" | "provider" | "model" | "sidebar_hidden">> & {
  task: string;
  depends_on?: string[];
  fresh_session?: boolean;
};
export type SlotDiff = { slot_id: string; path: string | null; diff: string; truncated: boolean };
export type SidebarProject = Pick<ProjectSummary, "id" | "title" | "lifecycle" | "anchor_thread_id"> & {
  has_open_gate: boolean;
  members: (SlotPulse & Pick<SlotView, "thread_id" | "provider" | "sidebar_hidden">)[];
};

type RunState = "idle" | "running" | "waiting_approval" | "archived";
export type ProjectActivity = {
  id: string;
  kind: string;
  name?: string;
  title: string;
  summary?: string;
  ok?: boolean | null;
  pending?: boolean;
  status?: string;
};
export type ProjectMessage = {
  id: number;
  request_id: string | null;
  role: "user" | "assistant" | "system";
  text: string;
  status: "queued" | "running" | "done" | "failed";
  created_at: string;
  activities: ProjectActivity[];
  reply_to?: number | null;
  quoted_role?: Quote["quoted_role"] | null;
  quoted_text?: string | null;
};
export type ProjectFeedPage = {
  project_id: string;
  thread_id: string | null;
  run_state: RunState;
  messages: ProjectMessage[];
  next_cursor: string | null;
};
export type SendMessage = { text: string; request_id: string; mode?: "queue" | "steer" } & Partial<Quote>;
type SendResult = { ok: true; deduplicated: boolean; message: ProjectMessage };
type Turn = { message_id: number; request_id: string };
export type ProjectEvent = { project_id: string; slot_id: string | null } & (
  | { type: "project_updated"; revision: number; lifecycle: ProjectLifecycle }
  | (Turn & { type: "project_turn_started" })
  | (Turn & { type: "project_message_delta"; seq: number; delta: string; activities?: ProjectActivity[] })
  | (Turn & { type: "project_turn_done"; status: "done" | "failed" })
);

export type ProjectApi = HostBridge["api"]["fetch"];
export class ProjectRequestError extends Error {
  status: number;
  current?: ProjectRoomDetail;

  constructor(status: number, message: string, current?: ProjectRoomDetail) {
    super(message);
    this.status = status;
    this.current = current;
  }
}

function validSegment(value: string) {
  return !!value && value !== "." && value !== ".." && !/[/\\\0]/.test(value);
}

function segment(value: string) {
  if (!validSegment(value)) throw Error("无效的项目或成员标识");
  return encodeURIComponent(value);
}

export function projectHash(projectId?: string, slotId?: string, root = "#projects") {
  if (!projectId) return root;
  return root + "/" + segment(projectId) + (slotId ? "?slot=" + segment(slotId) : "");
}

export function parseProjectHash(hash: string, root = "#projects"): { projectId?: string; slotId?: string } {
  if (!hash.startsWith(root + "/")) return {};
  const match = /^([^/?#]+)(?:\?(.*))?$/.exec(hash.slice(root.length + 1));
  if (!match) return {};
  try {
    const projectId = decodeURIComponent(match[1]);
    if (!validSegment(projectId)) return {};
    const slotId = new URLSearchParams(match[2]).get("slot");
    return slotId && validSegment(slotId) ? { projectId, slotId } : { projectId };
  } catch {
    return {}; // Malformed percent escapes in a pasted project link.
  }
}

export function createProjectsClient(api: ProjectApi) {
  // The shell supplies the API prefix, agent credentials and auth failure handling.
  async function request<T>(path: string, options?: PluginRequest): Promise<T> {
    const response = await api(`plugins/${PROJECT_PLUGIN_ID}/api/projects` + path, options);
    if (!response.ok) {
      const { detail } = await response.json().catch(() => ({}));
      const message = typeof detail === "string" ? detail : detail?.message;
      throw new ProjectRequestError(response.status, message || "项目请求失败，请重试", detail?.current);
    }
    return response.json();
  }
  function write<T>(path: string, body: object, method = "POST") {
    if ("expected_revision" in body && (!Number.isSafeInteger(body.expected_revision) || Number(body.expected_revision) < 1)) {
      throw Error("无效的项目版本");
    }
    return request<T>(path, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  }
  const room = (id: string) => "/" + segment(id);
  const slot = (id: string, slotId: string) => room(id) + "/slots/" + segment(slotId);
  return {
    list: (includeArchived = false, signal?: AbortSignal) =>
      request<{ items: ProjectSummary[] }>("?include_archived=" + includeArchived, { signal }),
    listCodexImportCandidates: (signal?: AbortSignal) =>
      request<{ source_dir: string | null; items: CodexImportCandidate[]; threads?: CodexImportCandidate[] }>("/codex-candidates", { signal }),
    importCodexSquads: (payload: CodexImportPayload) => write<CodexImportResult>("/codex-import", payload),
    create: (body: ProjectCreate) => write<ProjectRoomDetail>("", body),
    detail: (id: string, signal?: AbortSignal, refresh = false) =>
      request<ProjectRoomDetail>(room(id) + "?refresh=" + refresh, { signal }),
    remove: (id: string) => request<{ ok: boolean; deleted_id: string }>(room(id), { method: "DELETE" }),
    update: (id: string, body: ProjectUpdate) => write<ProjectRoomDetail>(room(id) + "/state", body, "PATCH"),
    dispatch: (id: string, body: { expected_revision: number; slots: SlotTask[] }) =>
      write<ProjectRoomDetail>(room(id) + "/slots", body),
    integrate: (id: string, slotId: string, body: { expected_revision: number; verify_criteria?: string[] }) =>
      write<{ integrated_commit: string; changed_files: string[]; project: ProjectRoomDetail }>(slot(id, slotId) + "/integrate", body),
    diff(id: string, slotId: string, path: string, signal?: AbortSignal) {
      if (/^[a-z]:|[\\\0]/i.test(path) || path.split("/").some(part => !part || part === "." || part === "..")) {
        throw Error("请选择项目内的单个文件");
      }
      return request<SlotDiff>(slot(id, slotId) + "/diff?" + new URLSearchParams({ path }), { signal });
    },
    messages(id: string, cursor?: string | null, signal?: AbortSignal) {
      const query = new URLSearchParams();
      if (cursor != null) query.set("cursor", cursor);
      query.set("limit", "12");
      return request<ProjectFeedPage>(room(id) + "/messages?" + query, { signal });
    },
    async live(id: string, signal?: AbortSignal): Promise<ProjectLiveStatus> {
      try {
        return await request<ProjectLiveStatus>(room(id) + "/live", { signal });
      } catch {
        return { status: "idle" };
      }
    },
    async forgeWatches(id: string, signal?: AbortSignal): Promise<ForgeWatchItem[]> {
      try {
        const response = await api(
          "plugins/neko-plugin-forge-collab/api/forge/watches?" + new URLSearchParams({ target_id: id }),
          { signal },
        );
        if (!response.ok) return [];
        const data = await response.json();
        return Array.isArray(data?.watches) ? data.watches : [];
      } catch {
        return [];
      }
    },
    send: (id: string, body: SendMessage) => write<SendResult & { run_state: RunState }>(room(id) + "/messages", body),
    steer: (id: string, slotId: string, body: SendMessage) =>
      write<SendResult & { slot: SlotView }>(slot(id, slotId) + "/steer", body),
    desktopSidebar: () => request<{ projects: SidebarProject[]; hidden_ids: string[]; hidden_thread_ids: string[] }>("/desktop-sidebar"),
  };
}
export type ProjectsClient = ReturnType<typeof createProjectsClient>;

export function groupProjectsForInbox(items: readonly ProjectSummary[]) {
  const needsYou: ProjectSummary[] = [], exceptions: ProjectSummary[] = [], active: ProjectSummary[] = [], archived: ProjectSummary[] = [];
  for (const item of items) {
    if (item.lifecycle === "archived") archived.push(item);
    else if (item.lifecycle === "needs_you") needsYou.push(item);
    else if (item.lifecycle === "exception") exceptions.push(item);
    else active.push(item);
  }
  return { needsYou, exceptions, active, archived };
}

// randomUUID is unavailable over plain HTTP on a LAN.
export function projectRequestId(): string {
  if (crypto.randomUUID) return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  return Array.from(bytes, (byte, i) => ([4, 6, 8, 10].includes(i) ? "-" : "") + byte.toString(16).padStart(2, "0")).join("");
}

export type OptimisticMessage = Pick<ProjectMessage, "text" | "created_at" | "activities"> & Partial<Quote> & {
  id: string;
  role: "user";
  request_id: string;
  status: "sending" | "failed";
  error?: string;
};
export type FeedMessage = OptimisticMessage | (ProjectMessage & { lastSeq?: number });

export function createOptimisticMessage(text: string, requestId = projectRequestId(), quote?: Quote): OptimisticMessage {
  return {
    ...quote,
    id: "local-" + requestId, request_id: requestId, text, role: "user", status: "sending",
    created_at: new Date().toISOString(), activities: [],
  };
}

export function messageKey(message: FeedMessage) {
  return message.request_id ? message.role + ":" + message.request_id : "id:" + message.id;
}

type Delta = Extract<ProjectEvent, { type: "project_message_delta" }>;
function terminal(message: FeedMessage) {
  return typeof message.id === "number" && (message.status === "done" || message.status === "failed");
}

// One feed per project. Both sides of a turn can share a request_id.
// Preserve the React key across optimistic insert, retries, deltas and the final snapshot.
export function reconcileMessages(
  current: readonly FeedMessage[],
  incoming: FeedMessage | readonly FeedMessage[] | Delta,
): FeedMessage[] {
  const result = [...current];
  for (const item of "request_id" in incoming ? [incoming] : incoming) {
    const delta = "type" in item;
    const id = delta ? item.message_id : item.id;
    const role = delta ? "assistant" : item.role;
    const index = result.findIndex(m => m.id === id || (item.request_id && m.request_id === item.request_id && m.role === role));
    const old = result[index];
    let next: FeedMessage;
    if (delta) {
      if (old && (terminal(old) || ("lastSeq" in old && old.lastSeq != null && item.seq <= old.lastSeq))) continue;
      next = {
        ...old,
        id: item.message_id, request_id: item.request_id, role: "assistant", status: "running",
        text: (old?.text ?? "") + item.delta, lastSeq: item.seq,
        created_at: old?.created_at ?? new Date().toISOString(), activities: item.activities ?? old?.activities ?? [],
      };
    } else {
      if (old && typeof old.id === "number") {
        if (typeof item.id === "string" || (terminal(old) && !terminal(item))) continue;
        if (old.status === "running" && item.status === "queued") continue;
      }
      next = item;
      if (old && "lastSeq" in old && !terminal(item) && typeof item.id === "number") {
        next = { ...item, text: old.text.startsWith(item.text) ? old.text : item.text,
          activities: old.activities.length ? old.activities : item.activities, lastSeq: old.lastSeq };
      }
    }
    if (index < 0) result.push(next);
    else result[index] = next;
  }
  return result;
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
