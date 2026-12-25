import { useEffect, useState } from "react";
import { ArrowLeft, GitBranch, ListChecks, Sparkles, Users } from "lucide-react";
import type { HostBridge } from "./workbench-bridge";
import type { ProjectGate, ProjectsClient } from "./projects-client";
import { GateCard, Notice, Pulse, SlotRepoBadge, useProjectDetail, useProjectEvents, type ProjectEvents } from "./project-shared";
import { ProjectChat } from "./project-chat";
import { RoadmapSheet } from "./roadmap-sheet";
import { SquadSheet } from "./squad-sheet";

type RoomProps = {
  client: ProjectsClient;
  id: string;
  subscribeEvents: ProjectEvents;
  bridge?: HostBridge;
  returnHash: string;
  slotId?: string;
  selectSlot: (id?: string) => void;
  back: () => void;
};

export function ProjectRoom({ client, id, subscribeEvents, bridge, returnHash, slotId, selectSlot, back }: RoomProps) {
  const [askError, setAskError] = useState("");
  const [revision, setRevision] = useState(0);
  const detail = useProjectDetail(client, id, revision, true);
  const { room, error, refresh, busy } = detail;
  // Only the contract tab is local. A member tab follows the hash, even on back/forward.
  const [contractOpen, setContractOpen] = useState(false);
  const [roadmapOpen, setRoadmapOpen] = useState(false);
  useEffect(() => {
    if (slotId) {
      setContractOpen(false);
      setRoadmapOpen(false);
    }
  }, [slotId]);
  const sheetOpen = room && (contractOpen || !!slotId);
  function showContract() {
    setRoadmapOpen(false);
    setContractOpen(true);
    if (slotId) selectSlot(undefined);
  }
  function showRoadmap() {
    setContractOpen(false);
    setRoadmapOpen(true);
    if (slotId) selectSlot(undefined);
  }
  useProjectEvents(subscribeEvents, event => {
    if (event.type === "sync") detail.reload();
    else if (event.project_id === id && event.type === "project_updated") {
      if (event.revision > revision) setRevision(previous => Math.max(previous, event.revision));
      else detail.reload();
    }
  });
  const progress = room?.summary.criteria_progress;
  const tracks = room?.state.tracks ?? [];
  const tracksDone = tracks.filter(t => t.status === "done").length;
  const gate = room?.state.active_gate;
  const archived = room && room.summary.lifecycle === "archived";
  async function askNeko(focusGate?: ProjectGate) {
    if (!bridge || !room) return;
    setAskError("");
    const title = contextLine(room.summary.title, 70);
    const criteria = `验收 ${progress?.verified ?? 0}/${progress?.total ?? 0}。`;
    const intent = contextLine(room.state.intent, 120);
    const gateTitle = focusGate ? contextLine(focusGate.title, 65) : "";
    const question = focusGate ? contextLine(focusGate.question, 130) : "";
    const failure = "无法带回主聊草稿，请重试。";
    try {
      // Compose directly from the click (before awaiting other work). The host
      // stages a quote and protects the existing draft; nothing is sent here.
      await bridge.chat.compose({
        mode: "preserve",
        text: focusGate ? "帮我梳理这个门禁的决策点和需要补充的证据。" : "帮我梳理这个项目的当前进度和下一步。",
        quote: {
          label: (focusGate ? `门禁：${gateTitle}` : `项目：${title}`).slice(0, 80),
          summary: focusGate ? `项目：${title} · v${room.state.revision}。${criteria}${question}`
            : `v${room.state.revision}。${criteria}${gate?.status === "open" ? "有门禁待拍板。" : ""}${intent}`,
          entity_ref: `project:${id}`,
          deep_link: returnHash,
        },
      });
    } catch {
      setAskError(failure);
      void bridge.ui.toast(failure, "warn").catch(() => {});
    }
  }
  return <div className="pr-root pr-room">
    <div className="pr-room-head">
      <div className="pr-column">
        <div className="pr-line">
          <button onClick={back} aria-label="返回项目列表"><ArrowLeft aria-hidden /></button>
          <h2>{room?.summary.title ?? "战情室"}</h2>
          {bridge && room && <button type="button" className="pr-ask-neko" onClick={() => void askNeko()}>
            <Sparkles aria-hidden />问 Neko
          </button>}
          <button disabled={!room} onClick={showRoadmap}>
            <GitBranch aria-hidden />路线图{tracks.length ? ` ${tracksDone}/${tracks.length}` : ""}
          </button>
          <button disabled={!room} onClick={showContract}><Users aria-hidden />Squad</button>
        </div>
        {room && <div className="pr-strip">
          <button onClick={showContract} title={room.state.intent}>
            <span>{room.state.intent || room.summary.repo_name}</span>
          </button>
          <button onClick={showContract}>
            <ListChecks aria-hidden />Criteria {progress?.verified}/{progress?.total}
          </button>
          {room.slots.map(slot => <button key={slot.slot_id} onClick={() => selectSlot(slot.slot_id)}>
            <Pulse slot={slot} />
            <SlotRepoBadge repo={slot.repo_path} projectRepo={room.summary.repo_path} />
          </button>)}
        </div>}
        {room && !archived && gate?.status === "open" &&
          <GateCard key={[gate.id, room.state.revision].join(":")} gate={gate} revision={room.state.revision}
            busy={busy || detail.stale} resolve={resolution => detail.resolveGate(resolution)}
            ask={bridge && <button type="button" className="pr-ask-neko" disabled={busy || detail.stale}
              onClick={() => void askNeko(gate)}><Sparkles aria-hidden />带门禁问 Neko</button>} />}
        {gate?.status !== "open" && room?.summary.attention_summary &&
          <button className="pr-attention" onClick={showContract}>{room.summary.attention_summary}</button>}
        {askError && <Notice text={askError} />}
        {!sheetOpen && error && <Notice text={error} retry={refresh} />}
      </div>
    </div>
    <ProjectChat client={client} id={id} archived={archived}
      hasDesktopAnchor={room?.summary.anchor_provider === "codex" && !!room?.summary.anchor_thread_id}
      subscribeEvents={subscribeEvents} bridge={bridge} showSquad={showContract} />
    {room && sheetOpen && <SquadSheet client={client} room={room} selected={slotId}
      select={slot => slot ? selectSlot(slot) : showContract()}
      close={() => {
        setContractOpen(false);
        if (slotId) selectSlot(undefined);
      }} busy={busy} error={error} refresh={refresh}
      integrate={slotId => void detail.mutate(async () => {
        const result = await client.integrate(id, slotId, { expected_revision: room.state.revision });
        return result.project;
      })} />}
    {room && roadmapOpen && <RoadmapSheet client={client} room={room}
      selectSlot={sid => {
        setRoadmapOpen(false);
        selectSlot(sid);
      }}
      close={() => setRoadmapOpen(false)} />}
  </div>;
}

function contextLine(value: string, limit: number) {
  return value.replace(/[\s\p{Cc}\p{Bidi_Control}]+/gu, " ").trim().slice(0, limit);
}
