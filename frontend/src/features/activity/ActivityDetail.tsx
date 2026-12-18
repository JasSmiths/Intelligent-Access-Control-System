import { AlertCircle, Camera, Check, Clock3, ExternalLink, Info, RefreshCw, ShieldAlert, X } from "lucide-react";
import React from "react";
import { createPortal } from "react-dom";
import { activityApi, type Movement, type Visit } from "../../api/activity";
import { notificationRunReceiptUrl } from "../../api/workflows";
import { isManualVisit, outcomes } from "./outcome";
import { isAbortError } from "../../api/client";
import { isRecord, titleCase } from "../../lib/format";
import { useCoordinatedRead } from "../../lib/useCoordinatedRead";
import { ErrorState, LoadingState } from "../../ui/primitives";
import { useModalFocus } from "../../ui/useModalFocus";
import { RecoveryEvidence } from "../missedExitRecovery/RecoveryAttempts";

type Props = {
  id: string;
  kind: "event" | "movement";
  admin: boolean;
  close: () => void;
  open: (kind: "event" | "movement", id: string) => void;
  onFlag: () => void;
};
const icons = { confirmed: Check, information: Info, pending: Clock3, failure: AlertCircle };
const timestamp = new Intl.DateTimeFormat(undefined, { dateStyle: "long", timeStyle: "short" });

export function ActivityDetail({ id, kind, admin, open, close, onFlag }: Props) {
  const panel = React.useRef<HTMLElement>(null);
  useModalFocus(panel, true, close);
  const [visit, setVisit] = React.useState<Visit>();
  const [movement, setMovement] = React.useState<Movement>();
  const [error, setError] = React.useState("");
  const [loading, setLoading] = React.useState(true);
  const [evidence, setEvidence] = React.useState(false);
  const [image, setImage] = React.useState(false);
  const read = React.useCallback(async (signal: AbortSignal) => {
    setLoading(true);
    setError("");
    try {
      let eventId: string | null = id;
      if (kind === "movement") {
        const record = await activityApi.movement(id, signal);
        if (signal.aborted) return;
        setMovement(record);
        eventId = record.access_event_id;
      }
      const result = eventId ? await activityApi.visit(eventId, signal) : undefined;
      if (!signal.aborted) setVisit(result);
    } catch (cause) {
      if (signal.aborted || isAbortError(cause)) return;
      setError(cause instanceof Error ? cause.message : "Unable to load activity.");
      throw cause;
    } finally {
      if (!signal.aborted) setLoading(false);
    }
  }, [id, kind]);
  const refresh = useCoordinatedRead(read, ({ type, payload }) => {
    // Family messages deliberately omit identifiers. An empty update still invalidates this read.
    if (type === "audit.log.created") {
      const { action } = isRecord(payload.log) ? payload.log : payload;
      return typeof action === "string" && (action.startsWith("access_device.command.") ||
        action.startsWith("resident.missed_exit.") ||
        (admin && action.startsWith("notification.")));
    }
    if (type.startsWith("movement_saga.")) {
      const linked = kind === "movement" ? id : visit?.movement_saga?.id;
      return !linked || !isRecord(payload.movement_saga) || !payload.movement_saga.id || payload.movement_saga.id === linked;
    }
    if (type !== "alerts.updated" && !type.startsWith("access_event.") && !type.startsWith("garage_door.open_")
      && !(admin && ["notification.sent", "notification.failed", "notification.skipped"].includes(type))) return false;
    const target = payload.access_event_id ?? payload.event_id ?? (type.startsWith("access_event.") ? payload.id : null);
    const eventId = kind === "event" ? id : movement?.access_event_id;
    return !target || !eventId || target === eventId || target === visit?.activity.related_event_id;
  }, true, 20);
  const retry = () => void refresh().catch(() => undefined);
  const item = visit || movement;
  const story = visit?.activity;
  const title = story?.title || (movement && outcomes[movement.outcome]?.label) || "Activity details";

  return createPortal(<div className="modal-backdrop activity-backdrop" onClick={(e) => { if (e.target === e.currentTarget) close(); }}>
    <aside className="activity-panel" role="dialog" aria-modal="true" ref={panel} aria-labelledby="visit-title">
      <header>
        <div>{item && <time dateTime={item.occurred_at}>{timestamp.format(new Date(item.occurred_at))}</time>}
          <h2 id="visit-title">{title}</h2>
          {item?.registration_number && !title.includes(item.registration_number) && <span>{item.registration_number}</span>}
        </div>
        <button className="icon-button" type="button" onClick={close} aria-label="Close activity details"><X size={20} /></button>
      </header>
      <div className="activity-body" role="region" aria-label="Activity details" tabIndex={0}>
        {error && <ErrorState title="Visit unavailable" description={error} onRetry={retry} retrying={loading} />}
        {loading && !item && <LoadingState label="Loading activity details…" />}
        {story && <ol className="activity-steps" aria-label="What happened">
          {story.steps.map((step, index) => {
            const Icon = icons[step.tone];
            return <li key={`${step.kind}-${index}`} className={step.tone}>
              <span><Icon size={16} aria-label={step.tone} /></span>{step.text}
            </li>;
          })}
        </ol>}
        {movement?.explanation && <p>{movement.explanation}</p>}
        {movement && !story && !movement.explanation && !loading && !error && <p>No access decision is linked to this movement.</p>}
        {story?.related_event_id && <button className="secondary-button" type="button"
          onClick={() => open("event", story.related_event_id!)}>{story.related_label}</button>}
        {visit?.snapshot_url && <div>
          <button className="secondary-button" type="button" aria-expanded={image} onClick={() => setImage(!image)}>
            <Camera size={16} /> {image ? "Hide snapshot" : "View snapshot"}
          </button>
          {image && <img className="activity-image" src={visit.snapshot_url} alt={`Snapshot for ${visit.registration_number}`} />}
        </div>}
        {admin && item && <details className="activity-evidence" onToggle={(e) => setEvidence(e.currentTarget.open)}>
          <summary>Technical evidence</summary>
          {evidence && <Evidence visit={visit} movement={movement} open={open} afterFlag={() => { onFlag(); retry(); }} />}
        </details>}
        {item && <button type="button" disabled={loading} className="activity-refresh" onClick={retry}>
          <RefreshCw size={14} /> {loading ? "Checking…" : "Refresh details"}
        </button>}
      </div>
    </aside>
  </div>, document.body);
}

function Evidence({ visit, movement, open, afterFlag }: {
  visit?: Visit; movement?: Movement; open: Props["open"]; afterFlag: () => void;
}) {
  const [pending, setPending] = React.useState(false);
  const [error, setError] = React.useState("");
  async function flag(id: string) {
    if (pending) return;
    setPending(true);
    setError("");
    try { await activityApi.flag(id); afterFlag(); }
    catch (cause) { setError(cause instanceof Error ? cause.message : "Unable to flag the movement."); }
    finally { setPending(false); }
  }
  return <>
    {visit && <p>{visit.source}{!isManualVisit(visit) && ` · ${Math.round(visit.confidence * 100)}% confidence`}<br /><code>{visit.id}</code></p>}
    {visit?.evidence?.map((record) => {
      const receipt = record.kind === "gate" || record.kind === "garage" || record.kind === "target";
      const href = receipt
        ? `/settings/command-history?kind=${record.kind === "gate" ? "gate" : "cover"}&command=${encodeURIComponent(record.id)}`
        : record.kind === "notification" ? notificationRunReceiptUrl(record.id)
        : record.kind === "audit" ? `/logs?episode=audit:${encodeURIComponent(record.id)}` : undefined;
      return <section className="activity-record" key={record.id}>
        <strong>{record.label}</strong><span>{record.value}</span>
        <code>{record.id}</code>
        {record.kind === "movement" && movement?.id !== record.id &&
          <button type="button" className="secondary-button" onClick={() => open("movement", record.id)}>Review movement</button>}
        {href && <a href={href} target="_blank" rel="noreferrer">{record.kind === "audit" ? "Open audit record" : "Open receipt"} <ExternalLink size={13} /></a>}
        {record.kind === "recovery" && <RecoveryEvidence selectedId={record.id} />}
      </section>;
    })}
    {movement && <section className="activity-record">
      <strong>Movement history</strong>
      {movement.failure_detail && <p>{movement.failure_detail}</p>}
      {movement.state_history?.map((entry, i) => <div key={i}>{titleCase(entry.state)} · {entry.detail}</div>)}
      {movement.gate_commands?.map((command) => <div key={command.id}>{command.reason} · {titleCase(command.state)} · {command.gate_state || "Unknown"}</div>)}
      {movement.reconciliation_required ? <p>Flagged for review</p> :
        <button type="button" className="secondary-button" disabled={pending} onClick={() => void flag(movement.id)}>
          <ShieldAlert size={16} /> {pending ? "Flagging…" : "Flag for review"}
        </button>}
      {error && <p role="alert">{error}</p>}
    </section>}
  </>;
}
