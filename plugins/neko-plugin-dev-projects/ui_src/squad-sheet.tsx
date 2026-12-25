import { useEffect, useState } from "react";
import { Circle, CircleCheck, FileDiff, GitMerge, Send } from "lucide-react";
import {
  projectRequestId, type ProjectRoomDetail, type ProjectsClient, type SlotDiff, type SlotView,
} from "./projects-client";
import { errorText, Notice, ProjectSheet, Pulse, slotActivityLabel, SlotRepoBadge, slotStageLabel } from "./project-shared";

type SquadProps = {
  client: ProjectsClient;
  room: ProjectRoomDetail;
  selected?: string;
  select: (slotId?: string) => void;
  busy: boolean;
  error: string;
  refresh: () => void;
  close: () => void;
  integrate: (slotId: string) => void;
};

const taskModes = { execute: "执行任务", review: "审阅任务", design: "设计任务", research: "调研任务" };
const workspaces = { worktree: "独立工作区", shared: "共享工作区", scratch: "临时工作区" };
const verificationKinds = { merge: "合并代码", test: "运行测试", e2e: "验证完整使用流程", manual: "人工检查" };
const fileStatuses = new Map([
  ["A", "新增"], ["M", "修改"], ["D", "删除"], ["R", "重命名"], ["C", "复制"], ["T", "类型变更"],
]);

export function SquadSheet(props: SquadProps) {
  const { room, close, selected, select, error, refresh } = props;
  const { state, slots, summary } = room;
  const member = slots.find(slot => slot.slot_id === selected);
  const branches = [summary.default_branch, summary.integration_branch].filter(Boolean).join(" → ");
  return <ProjectSheet title="小队" close={close}>
    <div className="pr-actions pr-tabs">
      <button aria-pressed={!member} onClick={() => select(undefined)}>项目契约</button>
      {slots.map(slot => <button key={slot.slot_id} aria-pressed={member === slot} onClick={() => select(slot.slot_id)}>
        <Pulse slot={slot} />
        <SlotRepoBadge repo={slot.repo_path} projectRepo={summary.repo_path} />
      </button>)}
    </div>
    {error && <Notice text={error} retry={refresh} />}
    {selected && !member && <Notice text="项目中没有该成员，已显示项目契约。" />}
    {member ? <Member {...props} key={member.slot_id} member={member} /> : <>
      <h3>{summary.title}</h3>
      <p>{state.intent || "尚未设置目标"}</p>
      <small>{[summary.repo_name, branches, "v" + state.revision].filter(Boolean).join(" · ")}</small>
      {state.open_blockers.map(b => <Notice key={b.id} text={(b.slot_id ? "@" + b.slot_id + " · " : "") + b.summary} />)}
      <h3>不变量</h3>
      <Rules items={state.invariants} />
      <h3>契约</h3>
      <Rules items={state.contracts} />
      <h3>验收标准 {summary.criteria_progress.verified}/{state.criteria.length}</h3>
      {!state.criteria.length && <p>暂无验收项</p>}
      {state.criteria.map(c => <div key={c.id} className="pr-criterion">
        {c.verified_at ? <CircleCheck className="pr-ok" aria-label="已验收" /> : <Circle aria-label="待验收" />}
        <div>{c.text}
          <small>验收方式 · {verificationKinds[c.verification_kind ?? "merge"] ?? "方式未知"}</small>
          {c.detail && <p>{c.detail}</p>}
          {c.evidence && <small>证据 · {c.evidence}</small>}
          {c.verified_by && <small>已由 {c.verified_by} 验收</small>}
        </div>
      </div>)}
    </>}
  </ProjectSheet>;
}

function Rules({ items }: { items: string[] }) {
  return items.length ? <ul>{items.map((item, i) => <li key={i}>{item}</li>)}</ul> : <small>暂无</small>;
}

function Member({ member, client, room, busy, refresh, integrate }: SquadProps & { member: SlotView }) {
  const [path, setPath] = useState("");
  const { summary } = room;
  const target = member.integration_branch || summary.integration_branch;
  const mode = member.task_mode ?? (member.read_only || member.continuity === "clean" ? "review" : "execute");
  const closed = member.stage === "integrated" || member.stage === "retired" || summary.lifecycle === "archived";
  const unsafe = member.dirty_count > 0 || member.outside_touches.length > 0 || member.forbid_violations.length > 0;
  const selected = member.changed_files.find(file => file.path === path);
  return <>
    <div className="pr-line">
      <h3>@{member.handle} <SlotRepoBadge repo={member.repo_path} projectRepo={summary.repo_path} /></h3>
      <small>{taskModes[mode] ?? "任务类型未知"} · {slotStageLabel(member.stage)} · {slotActivityLabel(member.activity)} · {member.read_only ? "只读" : workspaces[member.workspace] ?? "工作区未知"}</small>
    </div>
    <p>{member.goal}</p>
    {member.receipt_summary && <p>{member.receipt_summary}</p>}
    {!!member.verification?.length && <>
      <h3>验证记录</h3>
      <Rules items={member.verification} />
    </>}
    {!!member.assumptions?.length && <>
      <h3>额外设定</h3>
      <Rules items={member.assumptions} />
    </>}
    {!!member.deliverables?.length && <>
      <h3>交付物</h3>
      <ul>{member.deliverables.map(({ kind, label, target, detail }, i) => <li key={i}>
        {kind} · {label}
        {target && <small>{target}</small>}
        {detail && <small>{detail}</small>}
      </li>)}</ul>
    </>}
    <div>允许修改 · {member.read_only ? "只读" : member.touches.join("、") || "未指定"}</div>
    <div>禁止修改 · {member.forbid.join("、") || "未指定"}</div>
    {!!member.criteria_ids.length && <p>关联验收项 · {member.criteria_ids.join("、")}</p>}
    {!!member.dirty_count && <Notice text={member.dirty_count + " 项改动未提交，暂不能合流"} />}
    {!!member.outside_touches.length && <Notice text={"越界改动 · " + member.outside_touches.join("、")} />}
    {!!member.forbid_violations.length && <Notice text={"触碰禁区 · " + member.forbid_violations.join("、")} />}
    <div className="pr-line">
      <h3>文件变更 · {member.changed_files.length}</h3>
      <button onClick={refresh}>刷新</button>
    </div>
    {member.changed_files.map(file => <button className="pr-file" key={file.path}
      aria-expanded={path === file.path} onClick={() => setPath(path === file.path ? "" : file.path)}>
      <FileDiff aria-hidden /><span>{fileStatuses.get(file.status[0]) ?? "变更"} · {file.path}</span>
      <span className="pr-ok">+{file.additions}</span><span className="pr-minus">−{file.deletions}</span>
    </button>)}
    {selected && <Diff key={JSON.stringify([path, member.updated_at])} client={client}
      id={summary.id} slotId={member.slot_id} path={path} />}
    {!closed && <>
      {target && !member.read_only && member.workspace === "worktree" && <button className="pr-secondary"
        disabled={busy || unsafe || member.activity !== "quiescent"} onClick={() => integrate(member.slot_id)}>
        <GitMerge aria-hidden />合流至 {target}
      </button>}
      <Steer client={client} id={summary.id} member={member} refresh={refresh} />
    </>}
  </>;
}

function Steer({ client, id, member, refresh }: Pick<SquadProps, "client" | "refresh"> & { id: string; member: SlotView }) {
  const [text, setText] = useState("");
  const [request, setRequest] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [sent, setSent] = useState(false);
  async function steer() {
    if (!text.trim() || busy) return;
    const request_id = request || projectRequestId();
    setRequest(request_id);
    setBusy(true);
    setError("");
    try {
      await client.steer(id, member.slot_id, { text: text.trim(), request_id, mode: "steer" });
      setText("");
      setRequest("");
      setSent(true);
      refresh();
    } catch (e) { setError(errorText(e)); }
    finally { setBusy(false); }
  }
  return <form className="pr-steer" onSubmit={e => { e.preventDefault(); void steer(); }}>
    <label>纠偏 · @{member.handle}
      <textarea value={text} disabled={busy} placeholder="告诉成员需要调整的方向…" onChange={e => {
        setText(e.target.value);
        setRequest("");
        setError("");
        setSent(false);
      }} />
    </label>
    {error && <Notice text={error} />}
    {sent && <small role="status">纠偏已发送</small>}
    <button disabled={busy || !text.trim()} className="pr-primary"><Send aria-hidden />{error ? "重发纠偏" : "发送纠偏"}</button>
  </form>;
}

function Diff({ client, id, slotId, path }: { client: ProjectsClient; id: string; slotId: string; path: string }) {
  const [preview, setPreview] = useState<SlotDiff>();
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    async function load() {
      try {
        const result = await client.diff(id, slotId, path, signal);
        if (!signal.aborted) setPreview(result);
      } catch (e) { if (!signal.aborted) setError(errorText(e)); }
    }
    void load();
    return () => controller.abort();
  }, [client, id, slotId, path]);
  if (error) return <Notice text={error} />;
  if (!preview) return <p role="status">正在读取差异…</p>;
  return <div className="pr-diff">
    <strong>{path}</strong>
    <pre tabIndex={0}>{preview.diff || "暂无文本差异"}</pre>
    {preview.truncated && <small>差异过长，仅展示截取部分</small>}
  </div>;
}
