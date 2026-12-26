import { useEffect, useMemo, useState } from "react";
import { ArrowRight, CheckCircle2, Circle, CircleAlert, ExternalLink, GitMerge, Loader2, RefreshCw } from "lucide-react";
import type { ForgeWatchItem, ProjectRoomDetail, ProjectsClient, ProjectTrack, SlotView } from "./projects-client";
import { ProjectSheet, slotStageLabel } from "./project-shared";

type RoadmapProps = {
  client: ProjectsClient;
  room: ProjectRoomDetail;
  selectSlot: (slotId: string) => void;
  close: () => void;
};

function watchUrl(w: ForgeWatchItem): string {
  const scheme = /^(?:127\.0\.0\.1|localhost)(?::|$)/.test(w.host) ? "http" : "https";
  if (w.forge === "github") {
    return `${scheme}://${w.host}/${w.repo}/${w.kind === "mr" ? "pull" : "issues"}/${w.iid}`;
  }
  return `${scheme}://${w.host}/${w.repo}/-/${w.kind === "mr" ? "merge_requests" : "issues"}/${w.iid}`;
}

function shortRef(w: ForgeWatchItem): string {
  const repo = w.repo.split("/").pop() || w.repo;
  return `${repo}${w.kind === "mr" ? "!" : "#"}${w.iid}`;
}

function normalizeRefUrl(raw: string): { label: string; url?: string; matchKey?: string } {
  const trimmed = raw.trim();
  const gl = /^https?:\/\/([^/]+)\/(.+?)\/-\/(issues|merge_requests)\/(\d+)/.exec(trimmed);
  if (gl) {
    const repo = gl[2];
    const kind = gl[3] === "merge_requests" ? "mr" : "issue";
    const shortRepo = repo.split("/").pop() || repo;
    return {
      label: `${shortRepo}${kind === "mr" ? "!" : "#"}${gl[4]}`,
      url: trimmed,
      matchKey: `${repo}:${kind}:${gl[4]}`,
    };
  }
  const gh = /^https?:\/\/([^/]+)\/([^/]+\/[^/]+)\/(issues|pull)\/(\d+)/.exec(trimmed);
  if (gh) {
    const repo = gh[2];
    const kind = gh[3] === "pull" ? "mr" : "issue";
    const shortRepo = repo.split("/").pop() || repo;
    return {
      label: `${shortRepo}${kind === "mr" ? "!" : "#"}${gh[4]}`,
      url: trimmed,
      matchKey: `${repo}:${kind}:${gh[4]}`,
    };
  }
  const shorthand = /^([a-zA-Z0-9._-]+)([!#])(\d+)$/.exec(trimmed);
  if (shorthand) {
    return {
      label: trimmed,
      matchKey: `${shorthand[1]}:${shorthand[2] === "!" ? "mr" : "issue"}:${shorthand[3]}`,
    };
  }
  return { label: trimmed };
}

function watchTone(w?: ForgeWatchItem): { text: string; tone: "ok" | "active" | "danger" | "muted" } {
  if (!w) return { text: "", tone: "muted" };
  if (w.last_state === "merged") return { text: "已合入", tone: "ok" };
  if (w.last_state === "closed") return { text: "已关闭", tone: "muted" };
  if (w.last_unmergeable) return { text: "冲突", tone: "danger" };
  if (w.last_ci_status === "failed") return { text: "CI 失败", tone: "danger" };
  if (w.last_ci_status === "success") return { text: "CI 通过", tone: "ok" };
  if (w.last_ci_status === "running" || w.last_ci_status === "pending") return { text: "CI 运行中", tone: "active" };
  if (w.last_ci_status === "manual") return { text: "待触发", tone: "muted" };
  return { text: w.kind === "issue" ? "跟进中" : "进行中", tone: "muted" };
}

function computeLayers(tracks: ProjectTrack[]): ProjectTrack[][] {
  const byId = new Map(tracks.map(t => [t.id, t]));
  const depthCache = new Map<string, number>();
  function depthOf(id: string, visiting = new Set<string>()): number {
    if (depthCache.has(id)) return depthCache.get(id)!;
    if (visiting.has(id)) return 0;
    visiting.add(id);
    const t = byId.get(id);
    if (!t || !t.depends_on.length) {
      depthCache.set(id, 0);
      return 0;
    }
    const d = 1 + Math.max(...t.depends_on.map(dep => depthOf(dep, new Set(visiting))));
    depthCache.set(id, d);
    return d;
  }
  const groups = new Map<number, ProjectTrack[]>();
  for (const t of tracks) {
    const d = depthOf(t.id);
    const list = groups.get(d) ?? [];
    list.push(t);
    groups.set(d, list);
  }
  return [...groups.entries()].sort((a, b) => a[0] - b[0]).map(([, list]) => list);
}

function TrackStatusIcon({ status }: { status: ProjectTrack["status"] }) {
  if (status === "done") return <CheckCircle2 size={15} className="pr-ok" aria-label="已完成" />;
  if (status === "blocked") return <CircleAlert size={15} className="pr-rm-danger-icon" aria-label="受阻" />;
  if (status === "active") return <Loader2 size={15} className="pr-rm-active-icon" aria-label="推进中" />;
  return <Circle size={15} className="pr-rm-muted-icon" aria-label="待启动" />;
}

export function RoadmapSheet({ client, room, selectSlot, close }: RoadmapProps) {
  const [watches, setWatches] = useState<ForgeWatchItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [tick, reload] = useState(0);

  useEffect(() => {
    const ctrl = new AbortController();
    setLoading(true);
    client.forgeWatches(room.summary.id, ctrl.signal).then(items => {
      if (!ctrl.signal.aborted) {
        setWatches(items);
        setLoading(false);
      }
    });
    return () => ctrl.abort();
  }, [client, room.summary.id, tick]);

  const tracks = room.state.tracks ?? [];
  const layers = useMemo(() => computeLayers(tracks), [tracks]);
  const titleById = useMemo(() => new Map(tracks.map(t => [t.id, t.title])), [tracks]);
  const slotById = useMemo(() => new Map<string, SlotView>(room.slots.map(s => [s.slot_id, s])), [room.slots]);

  const watchIndex = useMemo(() => {
    const map = new Map<string, ForgeWatchItem>();
    for (const w of watches) {
      map.set(`${w.repo}:${w.kind}:${w.iid}`, w);
      const shortRepo = w.repo.split("/").pop() || w.repo;
      map.set(`${shortRepo}:${w.kind}:${w.iid}`, w);
    }
    return map;
  }, [watches]);

  const openWatches = useMemo(
    () => watches.filter(w => w.kind === "mr" && w.last_state === "opened"),
    [watches],
  );
  const mergedCount = useMemo(
    () => watches.filter(w => w.kind === "mr" && w.last_state === "merged").length,
    [watches],
  );

  return <ProjectSheet title="交付路线图" close={close}>
    <div className="pr-rm-head">
      <small>
        {tracks.length ? `${tracks.filter(t => t.status === "done").length}/${tracks.length} 条线完成` : "按实时外部 PR/MR 自动汇总"}
        {watches.length ? ` · 外部 PR/MR 已合 ${mergedCount} / 进行中 ${openWatches.length}` : ""}
      </small>
      <button type="button" onClick={() => reload(v => v + 1)} disabled={loading}>
        <RefreshCw size={13} aria-hidden />{loading ? "同步中…" : "刷新"}
      </button>
    </div>

    {!!layers.length ? <div className="pr-rm-layers">
      {layers.map((layer, idx) => <section key={idx} className="pr-rm-stage">
        <div className="pr-rm-stage-label">阶段 {idx + 1}</div>
        <div className="pr-rm-cards">
          {layer.map(track => <article key={track.id} className="pr-rm-card" data-status={track.status}>
            <header className="pr-rm-card-head">
              <TrackStatusIcon status={track.status} />
              <strong>{track.title}</strong>
            </header>
            {!!track.depends_on.length && <div className="pr-rm-deps">
              <ArrowRight size={12} aria-hidden />
              <span>依赖：{track.depends_on.map(dep => titleById.get(dep) || dep).join("、")}</span>
            </div>}
            {!!track.refs.length && <div className="pr-rm-chips">
              {track.refs.map(raw => {
                const parsed = normalizeRefUrl(raw);
                const live = parsed.matchKey ? watchIndex.get(parsed.matchKey) : undefined;
                const status = watchTone(live);
                const href = parsed.url || (live ? watchUrl(live) : undefined);
                const content = <>
                  <GitMerge size={12} aria-hidden />
                  <span>{parsed.label}</span>
                  {status.text && <em>{status.text}</em>}
                  {href && <ExternalLink size={11} aria-hidden />}
                </>;
                return href
                  ? <a key={raw} className="pr-rm-chip" data-tone={status.tone} href={href} target="_blank" rel="noreferrer">{content}</a>
                  : <span key={raw} className="pr-rm-chip" data-tone={status.tone}>{content}</span>;
              })}
            </div>}
            {!!track.slot_ids.length && <div className="pr-rm-chips">
              {track.slot_ids.map(sid => {
                const slot = slotById.get(sid);
                const tone = !slot ? "muted"
                  : (slot.activity === "failed" || slot.stage === "blocked") ? "danger"
                  : slot.activity === "running" ? "active"
                  : (slot.stage === "accepted" || slot.stage === "integrated") ? "ok" : "muted";
                return <button key={sid} type="button" className="pr-rm-chip" data-tone={tone}
                  onClick={() => { close(); selectSlot(sid); }}>
                  <span>@{slot?.handle || sid}</span>
                  {slot && <em>{slotStageLabel(slot.stage)}</em>}
                </button>;
              })}
            </div>}
            {track.note && <p className="pr-rm-note">{track.note}</p>}
          </article>)}
        </div>
      </section>)}
    </div> : <div className="pr-rm-empty">
      {openWatches.length ? <>
        <p className="pr-muted">暂未编排阶段路线，以下为当前进行中的外部 PR/MR（你可以直接让主会话帮你按依赖分阶段整理）：</p>
        <div className="pr-rm-chips">
          {openWatches.map(w => {
            const st = watchTone(w);
            return <a key={w.ref_key} className="pr-rm-chip" data-tone={st.tone} href={watchUrl(w)} target="_blank" rel="noreferrer">
              <GitMerge size={12} aria-hidden />
              <span>{shortRef(w)}</span>
              <em>{st.text}</em>
              <ExternalLink size={11} aria-hidden />
            </a>;
          })}
        </div>
      </> : <p className="pr-muted">尚未配置路线图或绑定外部 PR/MR。</p>}
    </div>}
  </ProjectSheet>;
}
