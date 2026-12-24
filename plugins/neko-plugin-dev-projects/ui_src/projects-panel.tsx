import { useEffect, useMemo, useReducer, useState, type FormEvent } from "react";
import { Archive, ArchiveRestore, ChevronDown, ChevronRight, Download, FolderGit2, ListChecks, Plus, Sparkles, Trash2 } from "lucide-react";
import {
  createProjectsClient, groupProjectsForInbox, parseProjectHash, projectHash, type CodexImportCandidate, type ProjectApi,
  type ProjectSummary, type ProjectsClient,
} from "./projects-client";
import {
  errorText, GateCard, Notice, ProjectSheet, Pulse, useProjectDetail, useProjectEvents, type ProjectEvents,
} from "./project-shared";
import type { HostBridge } from "./workbench-bridge";
import { ProjectRoom } from "./project-room";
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
  const { projectId, slotId } = parseProjectHash(hash, routeHash);
  return projectId
    ? <ProjectRoom key={projectId} client={client} id={projectId} subscribeEvents={subscribeEvents}
      bridge={bridge} returnHash={projectHash(projectId, slotId, routeHash)}
      slotId={slotId} selectSlot={slot => writeHash(projectHash(projectId, slot, routeHash))} back={() => writeHash(routeHash)} />
    : <ProjectInbox client={client} subscribeEvents={subscribeEvents} open={id => writeHash(projectHash(id, undefined, routeHash))} />;
}

type InboxProps = { client: ProjectsClient; subscribeEvents: ProjectEvents; open: (id: string) => void };
type InboxAction = "archive" | "restore" | "remove";

function finished(item: ProjectSummary) {
  const { verified, total } = item.criteria_progress;
  return item.lifecycle !== "archived" && (item.lifecycle === "idle" || (total > 0 && verified === total));
}

export function ProjectInbox({ client, subscribeEvents, open }: InboxProps) {
  const [page, setPage] = useState<{ items: ProjectSummary[]; includesArchive: boolean; version: number }>();
  const [error, setError] = useState("");
  const [expanded, setExpanded] = useState(false);
  const [dialog, setDialog] = useState<"create" | "import">();
  const [importBusy, setImportBusy] = useState(false);
  const [importError, setImportError] = useState("");
  const [importReport, setImportReport] = useState("");
  const [selection, setSelection] = useState<Set<string>>();
  const [busy, setBusy] = useState(false);
  const [failures, setFailures] = useState(() => new Map<string, string>());
  const [report, setReport] = useState("");
  const [version, refresh] = useReducer(v => v + 1, 0);
  useProjectEvents(subscribeEvents, event => {
    // Writes publish per-project events. Reconcile the whole batch once at the end.
    if (!busy && event.type !== "project_message_delta") refresh();
  });
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    client.list(expanded, signal).then(result => {
      if (signal.aborted) return;
      setPage({ items: result.items, includesArchive: expanded, version });
      setSelection(prev => prev && new Set(result.items.filter(item => prev.has(item.id)).map(item => item.id)));
      setError("");
    }, e => {
      if (!signal.aborted) setError(errorText(e));
    });
    return () => controller.abort();
  }, [client, version, expanded]);

  const { needsYou, exceptions, active, archived } = groupProjectsForInbox(page?.items ?? []);
  const visible = [...needsYou, ...exceptions, ...active, ...(expanded ? archived : [])];
  const selected = visible.filter(item => selection?.has(item.id));
  const toArchive = selected.filter(item => item.lifecycle !== "archived");
  const all = visible.length > 0 && selected.length === visible.length;
  function choose(items: ProjectSummary[]) {
    setSelection(new Set(items.map(item => item.id)));
    setReport("");
  }
  function toggleItem(id: string) {
    const next = new Set(selection);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    setSelection(next);
    setReport("");
  }
  async function change(items: ProjectSummary[], action: InboxAction) {
    if (busy || !items.length) return;
    setBusy(true);
    setFailures(new Map());
    setReport("");
    const failed = new Map<string, string>();
    for (const item of items) {
      try {
        if (action === "remove") {
          const result = await client.remove(item.id);
          if (!result.ok || result.deleted_id !== item.id) throw Error("服务未确认移除，请刷新列表");
        } else {
          await client.update(item.id, { expected_revision: item.revision, archive: action === "archive" });
        }
      } catch (e) {
        failed.set(item.id, errorText(e));
      }
    }
    setFailures(failed);
    if (selection) {
      setSelection(new Set(failed.keys()));
      const verb = action === "remove" ? "移除" : "归档";
      setReport(`已${verb} ${items.length - failed.size} 个项目` + (failed.size ? `，${failed.size} 个失败，请查看卡片提示` : ""));
    }
    setBusy(false);
    refresh();
  }

  async function importSquads(selected: CodexImportCandidate[]) {
    if (importBusy || !selected.length) return;
    setImportBusy(true);
    setImportError("");
    const squads = selected.filter(item => item.kind !== "thread");
    const threads = selected.filter(item => item.kind === "thread");
    const history = squads.some(item => !item.live_in_codex);
    try {
      const payload: { squad_ids?: string[]; thread_ids?: string[]; only_live?: boolean; include_archived_as_archived?: boolean } = {};
      if (squads.length) {
        payload.squad_ids = squads.map(item => item.squad_id);
        payload.only_live = !history;
        payload.include_archived_as_archived = history;
      }
      if (threads.length) {
        payload.thread_ids = threads.map(item => item.anchor_thread_id);
      }
      const result = await client.importCodexSquads(payload);
      const processed = new Set(result.project_ids);
      const missing = selected.filter(item => !processed.has(item.kind === "thread" ? item.anchor_thread_id : item.squad_id)).length;
      const archived = result.items.some(item => item.lifecycle === "archived");
      setImportReport([
        `已导入 ${result.imported_count} 个小队，已同步 ${result.updated_count} 个。`,
        archived && "归档小队可在「已归档」中查看。",
        missing && `有 ${missing} 个小队未处理，请重新打开导入窗口查看。`,
      ].filter(Boolean).join(""));
      setDialog(current => current === "import" ? undefined : current);
    } catch (e) {
      setImportError(errorText(e));
    } finally {
      // A later squad can fail after earlier writes have succeeded.
      refresh();
      setImportBusy(false);
    }
  }
  const importButton = <button className="pr-secondary" disabled={importBusy} onClick={() => {
    setImportError("");
    setImportReport("");
    setDialog("import");
  }}><Download aria-hidden />{importBusy ? "导入中…" : "导入 Codex 小队"}</button>;
  function cards(group: ProjectSummary[]) {
    return <div className="pr-grid">{group.map(item =>
      <ProjectCard key={item.id} item={item} client={client} open={open} refresh={refresh}
        checked={selection?.has(item.id)} toggle={() => toggleItem(item.id)} busy={busy} refreshing={page?.version !== version}
        error={failures.get(item.id)} change={action => void change([item], action)} />
    )}</div>;
  }
  return <div className="pr-root pr-inbox">
    <div className="pr-column">
      <div className="pr-line pr-top">
        <h1>项目</h1>
        <div className="pr-actions">
          <button disabled={busy || importBusy} aria-pressed={!!selection} onClick={() => {
            setSelection(selection ? undefined : new Set());
            setReport("");
            setImportReport("");
          }}><ListChecks aria-hidden />{selection ? "完成整理" : "整理"}</button>
          {!selection && <>
            {importButton}
            <button className="pr-primary" onClick={() => setDialog("create")}><Plus aria-hidden />新建项目</button>
          </>}
        </div>
      </div>
      {selection && <div className="pr-organize" role="group" aria-label="整理项目">
        <div className="pr-actions">
          <strong aria-live="polite">已选 {selected.length} 个</strong>
          <button disabled={busy || !visible.length} onClick={() => choose(all ? [] : visible)}>{all ? "取消全选" : "全选"}</button>
          <button disabled={busy || !visible.some(finished)} onClick={() => choose(visible.filter(finished))}>全选已完结</button>
          <button className="pr-secondary" disabled={busy || !toArchive.length} onClick={() => void change(toArchive, "archive")}>
            <Archive aria-hidden />批量归档
          </button>
          <RemoveAction key={JSON.stringify(selected.map(item => [item.id, item.revision, item.lifecycle]))}
            batch items={selected} busy={busy} remove={() => void change(selected, "remove")} />
        </div>
        {selected.length > toArchive.length && <small>批量归档会跳过已归档项目。</small>}
        <div role="status">{busy ? "正在整理…" : report}</div>
      </div>}
      {importReport && <p role="status">{importReport}</p>}
      {dialog !== "import" && importError && <Notice text={importError} />}
      {error && <Notice text={error} retry={refresh} />}
      {!page && !error && <p role="status">正在读取项目…</p>}
      {!!needsYou.length && <>
        <h2 className="pr-attention"><Sparkles aria-hidden />等你处理 <small>Needs You · {needsYou.length}</small></h2>
        {cards(needsYou)}
      </>}
      {!!exceptions.length && <><h2>存在异常 <small>{exceptions.length}</small></h2>{cards(exceptions)}</>}
      {!!active.length && <><h2>推进中 <small>{active.length}</small></h2>{cards(active)}</>}
      {!selection && page && !exceptions.length && !active.length && !needsYou.length && <div className="pr-empty">
        <FolderGit2 aria-hidden /><h2>还没有进行中的项目</h2><p>从 Codex 继续已有的小队，或新建一个项目。</p>
        {importButton}
      </div>}
      <button className="pr-archive" disabled={busy} aria-expanded={expanded} onClick={() => {
        if (expanded && selection) choose(toArchive);
        setExpanded(!expanded);
      }}>
        <Archive aria-hidden />已归档 {expanded ? <ChevronDown aria-hidden /> : <ChevronRight aria-hidden />}
      </button>
      {expanded && (archived.length ? cards(archived) : !error &&
        <p role="status">{page?.includesArchive ? "暂无已归档项目" : "正在读取已归档项目…"}</p>)}
    </div>
    {dialog === "create" && <CreateProject client={client} open={open} close={() => setDialog(undefined)} />}
    {dialog === "import" && <CodexImportSheet client={client} close={() => setDialog(undefined)}
      busy={importBusy} error={importError} submit={importSquads} />}
  </div>;
}

function formatRelativeTime(iso: string) {
  const ts = Date.parse(iso);
  if (!Number.isFinite(ts)) return "";
  const mins = Math.max(0, Math.floor((Date.now() - ts) / 60000));
  if (mins < 60) return `${mins} 分钟前`;
  const hours = Math.floor(mins / 60);
  if (hours < 24) return `${hours} 小时前`;
  return `${Math.floor(hours / 24)} 天前`;
}

function CodexImportSheet({ client, close, busy, error, submit }: {
  client: ProjectsClient;
  close: () => void;
  busy: boolean;
  error: string;
  submit: (items: CodexImportCandidate[]) => void;
}) {
  const [squads, setSquads] = useState<CodexImportCandidate[]>();
  const [threads, setThreads] = useState<CodexImportCandidate[]>();
  const [loadError, setLoadError] = useState("");
  const [version, reload] = useReducer(v => v + 1, 0);
  const [tab, setTab] = useState<"squad" | "thread">("squad");
  const [showImported, setShowImported] = useState(false);
  const [showHistory, setShowHistory] = useState(false);
  const [query, setQuery] = useState("");
  const [repoFilter, setRepoFilter] = useState("");
  const [sectionFilter, setSectionFilter] = useState("");
  const [windowDays, setWindowDays] = useState<number>(3);
  const [checked, setChecked] = useState(new Set<string>());
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    setLoadError("");
    client.listCodexImportCandidates(signal).then(({ items, threads: nativeThreads = [] }) => {
      if (signal.aborted) return;
      const normalizedSquads = items.map(item => ({ ...item, kind: "squad" as const }));
      const normalizedThreads = nativeThreads.map(item => ({ ...item, kind: "thread" as const }));
      setSquads(normalizedSquads);
      setThreads(normalizedThreads);
      setChecked(new Set(normalizedSquads.filter(item => item.live_in_codex && !item.already_imported).map(item => item.squad_id)));
      if (!normalizedSquads.length && normalizedThreads.length) setTab("thread");
    }, e => {
      if (!signal.aborted) setLoadError(errorText(e));
    });
    return () => controller.abort();
  }, [client, version]);

  const loaded = squads !== undefined && threads !== undefined;
  const normalizedQuery = query.trim().toLowerCase();
  const cutoffMs = windowDays > 0 ? Date.now() - windowDays * 86400 * 1000 : 0;
  const repoOptions = useMemo(() => {
    const names = new Set((threads ?? []).map(item => item.repo_name).filter(Boolean));
    return [...names].sort();
  }, [threads]);
  const sectionOptions = useMemo(() => {
    const names = new Set((threads ?? []).map(item => item.section_name).filter((name): name is string => !!name));
    return [...names].sort();
  }, [threads]);
  const visibleSquads = (squads ?? []).filter(item =>
    (showImported || !item.already_imported) &&
    (showHistory || item.live_in_codex) &&
    (!normalizedQuery || `${item.title} ${item.repo_name}`.toLowerCase().includes(normalizedQuery))
  );
  const visibleThreads = (threads ?? []).filter(item => {
    if (!showImported && item.already_imported) return false;
    if (repoFilter && item.repo_name !== repoFilter) return false;
    if (sectionFilter === "__pinned__" && !item.pinned) return false;
    if (sectionFilter && sectionFilter !== "__pinned__" && item.section_name !== sectionFilter) return false;
    if (cutoffMs && !item.pinned) {
      const ts = Date.parse(item.updated_at);
      if (Number.isFinite(ts) && ts < cutoffMs) return false;
    }
    if (normalizedQuery && !`${item.title} ${item.repo_name} ${item.section_name ?? ""}`.toLowerCase().includes(normalizedQuery)) {
      return false;
    }
    return true;
  });
  const visible = tab === "squad" ? visibleSquads : visibleThreads;
  // A filter can hide a checked item. Only the rows still visible may be submitted.
  const selected = visible.filter(item => checked.has(item.squad_id));
  const all = visible.length > 0 && selected.length === visible.length;
  const syncing = selected.filter(item => item.already_imported).length;
  const action = !syncing ? "确认导入" : syncing === selected.length ? "确认同步" : "导入并同步";
  function toggle(rows: CodexImportCandidate[], value: boolean) {
    const next = new Set(checked);
    for (const { squad_id } of rows) {
      if (value) next.add(squad_id);
      else next.delete(squad_id);
    }
    setChecked(next);
  }

  return <ProjectSheet title="导入 Codex 小队" close={close}>
    {loadError && <Notice text={loadError} retry={reload} />}
    {!loadError && !loaded && <p role="status">正在查找小队…</p>}
    {loaded && !squads.length && !threads.length && <p role="status">未找到 Codex 小队。</p>}
    {loaded && (!!squads.length || !!threads.length) && <div className="pr-import">
      {!!threads.length && <div className="pr-actions pr-tabs" role="group" aria-label="导入来源">
        <button type="button" disabled={busy} aria-pressed={tab === "squad"} onClick={() => setTab("squad")}>
          小队（{squads.length}）
        </button>
        <button type="button" disabled={busy} aria-pressed={tab === "thread"} onClick={() => setTab("thread")}>
          原生会话（{threads.length}）
        </button>
      </div>}
      <p>
        {tab === "squad"
          ? "默认选中尚未导入的活跃小队。勾选已导入的小队可同步更新，非活跃小队将归入「已归档」。"
          : "按需勾选近期活跃的 Codex 原生会话加入 Neko。加入后可在两端继续同一条会话，派发成员后自动成为小队。"}
      </p>
      {(tab === "thread" || squads.length > 6) && <div className="pr-import-filters">
        <input type="search" value={query} disabled={busy} placeholder="搜索标题、目录或分组…"
          aria-label="搜索候选会话" onChange={event => setQuery(event.target.value)} />
        {tab === "thread" && <div className="pr-actions">
          {[1, 3, 7, 14].map(days => <button key={days} type="button" disabled={busy}
            aria-pressed={windowDays === days} onClick={() => setWindowDays(days)}>
            近 {days} 天
          </button>)}
          <button type="button" disabled={busy} aria-pressed={sectionFilter === "__pinned__"}
            onClick={() => setSectionFilter(sectionFilter === "__pinned__" ? "" : "__pinned__")}>
            置顶
          </button>
          {repoOptions.length > 1 && <select aria-label="按目录筛选" value={repoFilter} disabled={busy}
            onChange={event => setRepoFilter(event.target.value)}>
            <option value="">全部目录</option>
            {repoOptions.map(name => <option key={name} value={name}>{name}</option>)}
          </select>}
          {!!sectionOptions.length && <select aria-label="按分组筛选" value={sectionFilter === "__pinned__" ? "" : sectionFilter}
            disabled={busy} onChange={event => setSectionFilter(event.target.value)}>
            <option value="">全部分组</option>
            {sectionOptions.map(name => <option key={name} value={name}>{name}</option>)}
          </select>}
        </div>}
      </div>}
      <div className="pr-actions">
        <button disabled={busy} aria-pressed={showImported} onClick={() => setShowImported(!showImported)}>显示已导入</button>
        {tab === "squad" && <button disabled={busy} aria-pressed={showHistory} onClick={() => setShowHistory(!showHistory)}>显示非活跃</button>}
      </div>
      {visible.length ? <>
        <div className="pr-line">
          <small>已选 {selected.length} / {visible.length}</small>
          <button disabled={busy} onClick={() => toggle(visible, !all)}>{all ? "取消全选" : "全选"}</button>
        </div>
        {visible.map(item => <label key={item.squad_id} className="pr-candidate">
          <input type="checkbox" checked={checked.has(item.squad_id)} disabled={busy}
            onChange={event => toggle([item], event.target.checked)} />
          <span>
            <strong>{item.title}</strong>
            <small>
              {item.kind === "thread"
                ? [item.repo_name, item.pinned ? "置顶" : null, item.section_name, formatRelativeTime(item.updated_at)].filter(Boolean).join(" · ")
                : `${item.repo_name} · ${item.slot_count} 个槽位`}
            </small>
          </span>
          <span className="pr-candidate-state">
            <span className={item.live_in_codex ? "pr-ok" : undefined}>
              {item.kind === "thread" ? "原生会话" : item.live_in_codex ? "活跃" : "非活跃 · 归档"}
            </span>
            {item.already_imported && <small>已导入</small>}
          </span>
        </label>)}
      </> : <p role="status">{tab === "squad" ? "没有符合当前筛选条件的小队。" : "没有符合当前筛选条件的原生会话。"}</p>}
      <div className="pr-import-confirm">
        {error && <Notice text={error} />}
        <button className="pr-primary" disabled={busy || !selected.length} onClick={() => submit(selected)}>
          {busy ? "处理中…" : action + "（" + selected.length + "）"}
        </button>
      </div>
    </div>}
  </ProjectSheet>;
}

function RemoveAction({ items, busy, batch, remove }: {
  items: ProjectSummary[];
  busy: boolean;
  batch?: boolean;
  remove: () => void;
}) {
  const [confirming, setConfirming] = useState(false);
  return <>
    <button className="pr-remove" disabled={busy || !items.length} aria-expanded={confirming}
      onClick={() => setConfirming(!confirming)}>
      <Trash2 aria-hidden />{batch ? "批量移除" : "移除"}
    </button>
    {confirming && <div className="pr-confirm" role="group" aria-label="确认移除项目">
      <strong>{batch ? `移除所选的 ${items.length} 个项目？` : `移除「${items[0].title}」？`}</strong>
      {batch && <details>
        <summary>查看所选项目</summary>
        <ul>{items.map(item => <li key={item.id}>{item.title} · {item.repo_name}</li>)}</ul>
      </details>}
      <p>仅从 Neko 移除项目记录和消息，不影响源仓库与 Codex 工作树。Neko 自建的工作树和分支也会清理。</p>
      <div className="pr-actions">
        <button disabled={busy} onClick={() => setConfirming(false)}>取消</button>
        <button className="pr-remove" disabled={busy} onClick={() => {
          setConfirming(false);
          remove();
        }}>确认移除</button>
      </div>
    </div>}
  </>;
}

type CardProps = Pick<InboxProps, "client" | "open"> & {
  item: ProjectSummary;
  refreshing: boolean;
  refresh: () => void;
  checked?: boolean;
  toggle: () => void;
  busy: boolean;
  error?: string;
  change: (action: InboxAction) => void;
};
function ProjectCard({ item, client, open, refresh, refreshing, checked, toggle, busy, error, change }: CardProps) {
  const archived = item.lifecycle === "archived";
  const { verified, total } = item.criteria_progress;
  const isLightSession = total === 0 && item.slot_pulse.length === 0 && item.lifecycle !== "needs_you" && item.lifecycle !== "exception";
  const title = <span><strong>{item.title}</strong><small>{[item.repo_name, item.default_branch].filter(Boolean).join(" · ")}</small></span>;
  return <article className="pr-card" data-lifecycle={item.lifecycle} data-selected={checked}>
    {checked === undefined
      ? <button className="pr-project-link" disabled={busy} onClick={() => open(item.id)}>{title}<ChevronRight aria-hidden /></button>
      : <label className="pr-project-link">
        <input type="checkbox" checked={checked} disabled={busy} aria-label={"选择 " + item.title} onChange={toggle} />
        {title}
      </label>}
    {!isLightSession && <div className="pr-progress">
      <progress value={verified} max={total || 1} aria-label="验收进度" />Criteria {verified}/{total}
    </div>}
    <div className="pr-actions pr-card-actions">
      <div className="pr-pulses">
        {item.slot_pulse.slice(0, 4).map(slot => <Pulse key={slot.slot_id} slot={slot} />)}
        {item.slot_pulse.length > 4 && <span className="pr-more">+{item.slot_pulse.length - 4}</span>}
        {!item.slot_pulse.length && <small>{item.lifecycle === "active" ? "主聊进行中" : isLightSession ? "Codex 会话" : "暂无活跃成员"}</small>}
      </div>
      {checked === undefined && (archived ? <>
        <button disabled={busy} onClick={() => change("restore")}><ArchiveRestore aria-hidden />恢复</button>
        <RemoveAction key={item.revision} items={[item]} busy={busy} remove={() => change("remove")} />
      </> : <button disabled={busy} onClick={() => change("archive")}><Archive aria-hidden />归档</button>)}
    </div>
    {error && <Notice text={error} />}
    {item.lifecycle === "exception" && <p>{item.attention_summary}</p>}
    {item.lifecycle === "needs_you" && (checked === undefined
      ? <Attention item={item} client={client} refresh={refresh} busy={busy || refreshing} />
      : <small>{item.attention_summary}</small>)}
  </article>;
}

// Summaries contain an attention hint, but never a gate ID or approval options.
function Attention({ item, client, refresh, busy }: Pick<CardProps, "item" | "client" | "refresh" | "busy">) {
  const detail = useProjectDetail(client, item.id, item.revision);
  const gate = detail.room?.state.active_gate;
  return <>
    {gate?.status === "open" && detail.room && detail.room.summary.lifecycle !== "archived"
      ? <GateCard key={[gate.id, detail.room.state.revision].join(":")} gate={gate} revision={detail.room.state.revision}
        busy={busy || detail.busy || detail.stale} resolve={resolution => detail.resolveGate(resolution, refresh)} />
      : <p>{item.attention_summary}</p>}
    {detail.error && <Notice text={detail.error} retry={detail.refresh} />}
  </>;
}

function CreateProject({ client, open, close }: Pick<InboxProps, "client" | "open"> & { close: () => void }) {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const element = event.currentTarget;
    const form = new FormData(element);
    const field = (name: string) => String(form.get(name) ?? "").trim();
    if (!field("title") || !field("repo_path")) return setError("请填写项目名称和工作区路径");
    setBusy(true);
    try {
      const criteria = field("criteria").split("\n").map(line => line.trim()).filter(Boolean)
        .map((text, i) => ({ id: "c" + (i + 1), text }));
      const { summary } = await client.create({
        title: field("title"), repo_path: field("repo_path"), default_branch: field("default_branch") || undefined,
        intent: field("intent"), criteria,
      });
      // A delayed response must not redirect a user who already left the form.
      if (element.isConnected) open(summary.id);
    } catch (e) {
      setBusy(false);
      setError(errorText(e));
    }
  }
  return <ProjectSheet title="新建项目" close={close}>
    <form onSubmit={create}>
      <label>项目名称<input required name="title" placeholder="例如，网关重构" /></label>
      <label>工作区绝对路径（仓库或多仓目录）<input required name="repo_path" placeholder="/path/to/workspace" autoCapitalize="none" /></label>
      <label>基线分支或提交 SHA<input name="default_branch" placeholder="多分支仓库必填" autoCapitalize="none" /></label>
      <label>目标<textarea name="intent" placeholder="这次希望达成什么？" /></label>
      <label>验收标准<textarea name="criteria" placeholder="每行一条" /></label>
      {error && <Notice text={error} />}
      <button disabled={busy} className="pr-primary">{busy ? "创建中…" : "创建并进入战情室"}</button>
    </form>
  </ProjectSheet>;
}
