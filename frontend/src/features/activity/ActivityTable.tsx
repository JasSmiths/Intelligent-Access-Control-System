import { ArrowDownLeft, ArrowUpRight, Ban, CalendarDays, Camera, ChevronRight, ScanLine, TriangleAlert, X } from "lucide-react";
import React from "react";
import { createPortal } from "react-dom";
import type { HistoryVisit, Movement } from "../../api/activity";
import { visitorEventDisplayName } from "../../lib/format";
import { Badge, LoadingState } from "../../ui/primitives";
import { useModalFocus } from "../../ui/useModalFocus";
import { activityStatus } from "./outcome";

type Item = HistoryVisit | Movement;
type OpenDetails = (kind: "event" | "movement", id: string) => void;
const day = new Intl.DateTimeFormat(undefined, { weekday: "short", day: "numeric", month: "long", year: "numeric" });
const time = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });
const timestamp = new Intl.DateTimeFormat(undefined, { dateStyle: "long", timeStyle: "short" });

function visitName(item: HistoryVisit) {
  return item.person_name?.trim() || visitorEventDisplayName(item);
}

export function ActivityTable({ items, movements, open }: { items: Item[]; movements: boolean; open: OpenDetails }) {
  const [photo, setPhoto] = React.useState<HistoryVisit | null>(null);
  const days = new Map<string, Item[]>();
  for (const item of items) {
    const date = day.format(new Date(item.occurred_at));
    const rows = days.get(date);
    if (rows) rows.push(item);
    else days.set(date, [item]);
  }
  return <>
    <table className="activity-table" aria-label={movements ? "Movements" : "Visits"}>
      <thead><tr>
        <th scope="col">Time</th>
        <th scope="col">{movements ? "Vehicle" : "Person / Vehicle"}</th>
        <th scope="col">Movement</th>
        <th scope="col">Status</th>
        <th scope="col">{movements ? "Review" : "Alerts"}</th>
        {!movements && <th scope="col">Photo</th>}
        <th scope="col"><span className="sr-only">Details</span></th>
      </tr></thead>
      {Array.from(days, ([date, rows]) => <tbody key={date}>
        <tr><th scope="rowgroup" colSpan={movements ? 6 : 7}>
          <h2><CalendarDays size={15} aria-hidden />{date}</h2>
        </th></tr>
        {rows.map(item => <VisitRow key={item.id} item={item} open={open} preview={setPhoto} />)}
      </tbody>)}
    </table>
    {photo?.snapshot_url && <PhotoPreview item={photo} src={photo.snapshot_url} close={() => setPhoto(null)} />}
  </>;
}

function VisitRow({ item, open, preview }: { item: Item; open: OpenDetails; preview: (item: HistoryVisit) => void }) {
  const movement = "access_event_id" in item;
  const name = movement ? "" : visitName(item);
  const plate = item.registration_number || "Unknown vehicle";
  const primary = name || plate;
  const secondary = name ? plate : !movement && item.vehicle_description;
  const when = time.format(new Date(item.occurred_at));
  const status = activityStatus(item);
  const [Icon, direction] = item.outcome === "denied" ? [Ban, "Access attempt"] as const
    : item.direction === "entry" ? [ArrowDownLeft, "Arrival"] as const
    : item.direction === "exit" ? [ArrowUpRight, "Departure"] as const : [ScanLine, "Camera reading"] as const;
  const issue = movement ? item.reconciliation_required && "Needs review"
    : item.open_anomaly_count > 0 && `${item.open_anomaly_count} ${item.open_anomaly_count === 1 ? "alert" : "alerts"}`;

  return <tr className="activity-entry">
    <td className="activity-time"><time dateTime={item.occurred_at}>{when}</time></td>
    <td className="activity-subject">
      <button className="activity-row" type="button" aria-haspopup="dialog"
        aria-label={[primary, secondary, when, direction, status.label, issue].filter(Boolean).join(" ")}
        onClick={() => open(movement ? "movement" : "event", item.id)}>
        <strong>{primary}</strong> {secondary && <small>{secondary}</small>}
      </button>
    </td>
    <td className="activity-movement">
      <span><Icon className={status.tone} size={17} aria-hidden />{direction}</span>
    </td>
    <td className="activity-status"><Badge tone={status.tone}>{status.label}</Badge></td>
    <td className="activity-issue">
      {issue && <span><TriangleAlert size={15} aria-hidden />{issue}</span>}
    </td>
    {!movement && <td className="activity-photo">
      {item.snapshot_url && <button type="button" className="secondary-button"
        onClick={event => { event.currentTarget.focus({ preventScroll: true }); preview(item); }}
        aria-haspopup="dialog" aria-label={`View photo for ${plate} at ${when}`}>
        <Camera size={16} aria-hidden /><span>View</span>
      </button>}
    </td>}
    <td className="activity-chevron"><ChevronRight size={16} aria-hidden /></td>
  </tr>;
}

function PhotoPreview({ item, src, close }: { item: HistoryVisit; src: string; close: () => void }) {
  const ref = React.useRef<HTMLDivElement>(null);
  useModalFocus(ref, true, close);
  const [state, setState] = React.useState<"loading" | "ready" | "unavailable">("loading");
  const name = visitName(item);
  const stamp = item.snapshot_captured_at || item.occurred_at;
  return createPortal(<div className="modal-backdrop activity-photo-backdrop"
    onClick={event => { if (event.target === event.currentTarget) close(); }}>
    <div className="modal-card activity-preview" ref={ref} role="dialog" aria-modal="true" aria-labelledby="activity-photo-title">
      <header>
        <div>
          <h2 id="activity-photo-title">{name && `${name} · `}{item.registration_number}</h2>
          <time dateTime={stamp}>{item.snapshot_captured_at ? "Captured" : "Visit"} {timestamp.format(new Date(stamp))}</time>
        </div>
        <button className="icon-button" type="button" aria-label="Close photo" onClick={close}><X size={20} /></button>
      </header>
      {state === "loading" && <LoadingState label="Loading photo…" />}
      {state === "unavailable" ? <div className="activity-photo-error">
        <p role="alert">This photo is unavailable.</p>
        <button type="button" className="secondary-button" onClick={() => setState("loading")}>Try again</button>
      </div> : <img hidden={state !== "ready"} src={src} alt={`Snapshot for ${item.registration_number}`}
        onLoad={() => setState("ready")} onError={() => setState("unavailable")} />}
    </div>
  </div>, document.body);
}
