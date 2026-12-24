import { useEffect, useState } from "react";
import { ArrowLeft, ListChecks, Users } from "lucide-react";
import type { ProjectsClient } from "./projects-client";
import { GateCard, Notice, Pulse, SlotRepoBadge, useProjectDetail, useProjectEvents, type ProjectEvents } from "./project-shared";
import { ProjectChat } from "./project-chat";
import { SquadSheet } from "./squad-sheet";

type RoomProps = {
  client: ProjectsClient;
  id: string;
  subscribeEvents: ProjectEvents;
  slotId?: string;
  selectSlot: (id?: string) => void;
  back: () => void;
};

export function ProjectRoom({ client, id, subscribeEvents, slotId, selectSlot, back }: RoomProps) {
  const [revision, setRevision] = useState(0);
  const detail = useProjectDetail(client, id, revision, true);
  const { room, error, refresh, busy } = detail;
  // Only the contract tab is local. A member tab follows the hash, even on back/forward.
  const [contractOpen, setContractOpen] = useState(false);
  useEffect(() => { if (slotId) setContractOpen(false); }, [slotId]);
  const sheetOpen = room && (contractOpen || !!slotId);
  function showContract() {
    setContractOpen(true);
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
  const gate = room?.state.active_gate;
  const archived = room && room.summary.lifecycle === "archived";
  return <div className="pr-root pr-room">
    <div className="pr-room-head">
      <div className="pr-column">
        <div className="pr-line">
          <button onClick={back} aria-label="返回项目列表"><ArrowLeft aria-hidden /></button>
          <h2>{room?.summary.title ?? "战情室"}</h2>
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
            busy={busy || detail.stale} resolve={resolution => detail.resolveGate(resolution)} />}
        {gate?.status !== "open" && room?.summary.attention_summary &&
          <button className="pr-attention" onClick={showContract}>{room.summary.attention_summary}</button>}
        {!sheetOpen && error && <Notice text={error} retry={refresh} />}
      </div>
    </div>
    <ProjectChat client={client} id={id} archived={archived} subscribeEvents={subscribeEvents}
      showSquad={showContract} />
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
  </div>;
}
