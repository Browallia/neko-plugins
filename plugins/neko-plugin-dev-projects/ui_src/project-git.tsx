import { ArrowUpRight, ChevronRight } from "lucide-react";
import { Markdown } from "@neko/host-ui";
import type { Project, ProjectMessage, Watch } from "./projects-client";
import { Timestamp, taskLabels } from "./project-shared";

const states = new Map([
  ["open", "开放中"], ["opened", "开放中"], ["closed", "已关闭"], ["merged", "已合入"],
]);
const checks = new Map([
  ["success", "通过"], ["passed", "通过"], ["failed", "失败"], ["failure", "失败"], ["error", "出错"],
  ["running", "运行中"], ["in_progress", "运行中"], ["pending", "排队中"], ["queued", "排队中"],
  ["created", "已创建"], ["skipped", "已跳过"], ["canceled", "已取消"], ["cancelled", "已取消"],
  ["unavailable", "暂时无法读取"], ["manual", "等待手动启动"], ["blocked", "受阻"], ["timed_out", "超时"],
]);
const events = new Map([
  ["comment_added", "新评论"], ["mr_discovered", "新合并请求"], ["mr_updated", "合并请求更新"],
  ["mr_attention", "需要关注"], ["mr_merged", "已合入"], ["item_closed", "已关闭"],
  ["peer_hold", "团队动态"], ["inbox_item", "新通知"],
]);

// Only canonical references from Git, never an event's free-form description, become links.
function reference(key: string) {
  const match = /^(gitlab|github):([a-z0-9.-]+(?::\d+)?):([^:?#\\\s]+):(issue|mr):(\d+)$/i.exec(key);
  if (!match) return;
  const [, forge, host, repo, kind, number] = match;
  if (repo.split("/").some(part => !part || part === "." || part === "..")) return;
  const path = kind === "issue" ? "issues" : forge === "github" ? "pull" : "merge_requests";
  const scheme = /^(localhost|127\.0\.0\.1)(:|$)/.test(host) ? "http" : "https";
  const url = scheme + "://" + host + "/" + repo + (forge === "github" ? "/" : "/-/") + path + "/" + number;
  const label = repo + (kind === "issue" || forge === "github" ? "#" : "!") + number;
  return { url, label };
}

function RefLink({ value }: { value: string }) {
  const ref = reference(value);
  return ref ? <a href={ref.url} target="_blank" rel="noopener noreferrer">{ref.label}</a> : <span>{value}</span>;
}

function findWatch(value: string, items: Watch[], complete: boolean) {
  const raw = value.trim();
  const link = /^\[.*?\]\((https?:\/\/[^)\s]+)\)$/.exec(raw)?.[1] ?? raw;
  const canonical = link.split(/[?#]/)[0].replace(/\/$/, "");
  const matches = items.filter(w => {
    if (w.ref_key === raw) return true;
    const ref = reference(w.ref_key);
    if (!ref) return false;
    if (canonical === ref.url) return true;
    if (!complete) return false; // A second repo with the same short name may be outside this page.
    return [ref.label, ref.label.split("/").at(-1)].includes(raw);
  });
  return matches.length === 1 ? matches[0] : undefined;
}

function watchInfo(w: Watch, monitor: Project["monitoring"]) {
  const checked = Date.parse(w.checked_at || "");
  const finished = ["closed", "merged"].includes(w.last_state);
  const outdated = monitor?.automatic && !finished && Date.now() - checked > (monitor.interval || 180) * 2000;
  const notice = w.enabled === false ? "平台已停用或地址已更改" : w.check_failed ? "检查失败，显示上次结果"
    : !Number.isFinite(checked) ? "尚未核实" : outdated ? "检查已延迟" : "";
  return { checked, finished, notice };
}

export function monitoringInfo(monitor: Project["monitoring"]) {
  if (!monitor?.items.length || monitor.total > monitor.items.length) return {};
  const active = monitor.items.map(w => watchInfo(w, monitor)).filter(info => !info.finished);
  if (!active.length || active.some(info => info.notice)) return {};
  // The oldest active check is the last time all sources had been checked.
  const checked = new Date(Math.min(...active.map(info => info.checked))).toISOString();
  return { checked, automatic: monitor.automatic === true };
}

function GitStatus({ w, project }: { w: Watch; project: Project }) {
  const { finished, notice } = watchInfo(w, project.monitoring);
  const ci = w.last_ci_status;
  return <div className="pr-git">
    <div className="pr-facts">
      {w.mode && <span>{w.mode === "once" ? "提醒一次" : "持续跟进"}</span>}
      {w.intent === "dependency" && <span>等待合入</span>}
      <RefLink value={w.ref_key} />
      <span>{states.get(w.last_state) || "状态未知"}</span>
      {ci && <span className={/failed|failure|error|timed_out/.test(ci) ? "pr-warn" : ""}>CI {checks.get(ci) || ci}</span>}
      {!finished && !!w.last_unmergeable && <span className="pr-warn">暂不可合入</span>}
    </div>
    <small>{w.title}</small>
    {w.parent_ref_key && <div className="pr-meta">关联议题 <RefLink value={w.parent_ref_key} /></div>}
    <div className="pr-meta">
      {w.checked_at && <span>上次检查 <Timestamp value={w.checked_at} /></span>}
      {notice && <span className="pr-warn">{notice}</span>}
    </div>
  </div>;
}

function taskState(project: Project, id: number) {
  const task = project.tasks.find(t => (t as { id?: number } | null)?.id === id) as
    { title?: string; status: string; delivery_status?: string } | undefined;
  const state = task?.status === "done" ? task.delivery_status || task.status : task?.status;
  return { id, title: task?.title, label: taskLabels.get(state || "") || "状态未知",
    warn: !state || !["done", "queued", "running"].includes(state) };
}

function sourceUrl(ref: string) {
  if (!/^https?:\/\/[^\s\\]+$/i.test(ref)) return;
  try {
    const url = new URL(ref);
    if (!url.username && !url.password) return url.href;
  } catch { /* Keep invalid references as inert text. */ }
}

// Show exceptions before expansion. Never promote an old successful check over a failed read.
function watchLabel(w: Watch, project: Project) {
  const { notice, finished } = watchInfo(w, project.monitoring);
  if (notice) return { label: notice, warn: true };
  if (finished) return { label: states.get(w.last_state)!, warn: w.last_state === "closed" };
  const ci = w.last_ci_status;
  if (ci && !["success", "passed"].includes(ci)) {
    return { label: "CI " + (checks.get(ci) || ci), warn: !["running", "in_progress", "queued", "pending"].includes(ci) };
  }
  if (w.last_unmergeable) return { label: "暂不可合入", warn: true };
  if (ci) return { label: "CI 通过", warn: false };
  if (!states.has(w.last_state)) return { label: "状态未知", warn: true };
}

export function Tracks({ project }: { project: Project }) {
  const monitor = project.monitoring;
  const items = monitor?.items || [];
  const complete = !monitor || monitor.total <= items.length;
  const matched = new Set<Watch>();
  const tracks = project.tracks.map((track, index) => {
    const refs = track.refs.map(ref => {
      const watch = findWatch(ref, items, complete);
      if (watch) matched.add(watch);
      return { ref, watch };
    });
    const tasks = track.task_ids.map(id => taskState(project, id));
    const signals = [...tasks, ...refs.flatMap(({ watch }) => {
      const state = watch && watchLabel(watch, project);
      return state ? [state] : [];
    })];
    const labels = [...new Set(signals.map(signal => signal.label))];
    const warn = signals.some(signal => signal.warn);
    const label = signals.find(signal => signal.warn)?.label || (labels.length > 1 ? "多项进展" : labels[0]);
    const parts = /^([^\[\]\x60\n]{1,20}) · (.+)$/.exec(track.title);
    const name = parts?.[1] || track.title;
    const link = refs.length === 1 && name.length <= 20 && !name.includes("](") ? sourceUrl(refs[0].ref) : undefined;
    const note = track.note.trim();
    const short = note.length <= 24 && !note.includes("\n") && !/https?:/i.test(note);
    const description = parts?.[2] || (short ? note : "");
    const more = !!refs.length || !!tasks.length || (!!note && note !== description);
    const title = <strong><Markdown compact="label" text={name} /></strong>;
    const line = <>
      {!link && title}
      {description && <span className="pr-subject"><Markdown compact="label" text={description} /></span>}
      {label && <small className={warn ? "pr-warn" : ""}>{label}</small>}
      {more && <ChevronRight aria-hidden />}
    </>;
    return <li key={index} className={link ? "pr-linked" : undefined}>
      {link && <a href={link} target="_blank" rel="noopener noreferrer">{title}<ArrowUpRight aria-hidden /></a>}
      {more ? <details>
        <summary className="pr-track-line" aria-label={["查看详情", name, description, label].filter(Boolean).join(" · ")}>{line}</summary>
        <div className="pr-track-body">
          {note && note !== description && <p><Markdown compact="links" text={note} /></p>}
          {!!tasks.length && <div className="pr-facts">关联任务
            {tasks.map(task => <span key={task.id} title={task.title}>#{task.id} {task.label}</span>)}
          </div>}
          {refs.map(({ ref, watch }, i) => watch ? <GitStatus key={i} w={watch} project={project} />
            : <div key={i} className="pr-ref"><Markdown compact="links" text={ref} /></div>)}
        </div>
      </details> : <div className="pr-track-line">{line}</div>}
    </li>;
  });
  const other = items.filter(w => !matched.has(w));
  return <>
    {items.length > 0 && monitor?.automatic === false &&
      <p className="pr-warn">Git 后台检查已关闭。请在「Git 协作」里手动检查或开启后台检查。</p>}
    {!complete && <p className="pr-muted">共关注 {monitor?.total} 项，仅显示其中 {items.length} 项。</p>}
    {!!tracks.length && <ol className="pr-tracks" aria-label="工作主线">{tracks}</ol>}
    {!!other.length && <details className="pr-other" open={!tracks.length || other.some(w => watchLabel(w, project)?.warn)}>
      <summary>{tracks.length ? "其他关注" : "Git 关注"} · {other.length}</summary>
      {other.map((w, i) => <GitStatus key={i} w={w} project={project} />)}
    </details>}
  </>;
}

export function GitChanges({ changes }: { changes: NonNullable<ProjectMessage["changes"]> }) {
  const rows = changes.map((c, i) => <div className="pr-change" key={i}>
    <div className="pr-facts"><RefLink value={c.ref} /><span>{events.get(c.kind || "") || "新动态"}</span></div>
    <p>{c.text}</p>
  </div>);
  return <>{rows.slice(0, 3)}
    {rows.length > 3 && <details className="pr-other">
      <summary>查看其余 {rows.length - 3} 条动态</summary>{rows.slice(3)}
    </details>}
  </>;
}
