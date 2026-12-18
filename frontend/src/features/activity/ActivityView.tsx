import { Activity, ArrowDownLeft, ArrowUpRight, Ban, Camera, ChevronRight, RefreshCw, ScanLine } from "lucide-react";
import React from "react";
import type { Movement } from "../../api/activity";
import { visitOutcomes, type AccessEvent, type NavigateToView, type UserAccount } from "../../api/types";
import { visitorEventDisplayName } from "../../lib/format";
import { useHistoryPage } from "../../lib/useHistoryPage";
import { HistoryPagination } from "../../ui/HistoryPagination";
import { DateInput, Badge, EmptyState, ErrorState, LoadingState, Toolbar } from "../../ui/primitives";
import { RecoveryAttempts } from "../missedExitRecovery/RecoveryAttempts";
import { ActivityDetail } from "./ActivityDetail";
import { isManualVisit, outcomes } from "./outcome";
import "./activity.css";

const visits = [
  ["all", "All visits"], ["arrivals", "Arrivals"], ["departures", "Departures"], ["denied", "Denied"],
  ["attention", "Needs attention"]
] as const;
const adminViews = [
  ...visits, ["suppressed", "Suppressed"], ["needs_reconciliation", "Unresolved"],
  ["movements", "All movements"], ["recovery", "Recovery attempts"]
] as const;
const movements = ["movements", "suppressed", "needs_reconciliation"];
const day = new Intl.DateTimeFormat(undefined, { weekday: "short", day: "numeric", month: "long", year: "numeric" });
const time = new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" });

export function ActivityView({ user, search, navigate }: { user: UserAccount; search: string; navigate: NavigateToView }) {
  const query = new URLSearchParams(search);
  const admin = user.role === "admin";
  const available = admin ? adminViews : visits;
  const requested = query.has("attempt") ? "recovery" : query.get("filter") ??
    (/^\/movements\/?$/.test(window.location.pathname) || query.has("movement") ? "movements" : "all");
  const filter = available.find(([key]) => key === requested)?.[0] ?? "all";
  const event = query.get("event"), movement = admin ? query.get("movement") : null;
  function show(next: string, id?: string, kind = "event", replace = false) {
    const params = new URLSearchParams();
    if (next !== "all") params.set("filter", next);
    if (id) params.set(kind, id);
    navigate("activity", { search: params.size ? `?${params}` : "", replace });
  }
  return <section className="view-stack activity-view">
    <Toolbar title="Activity" icon={Activity}>
      <select className="activity-picker" aria-label="Activity view" value={filter} onChange={(e) => show(e.target.value)}>
        {available.map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select>
    </Toolbar>
    <div className="activity-switch" role="group" aria-label="Activity views">
      {available.map(([key, label]) => <button type="button" key={key} aria-pressed={filter === key}
        onClick={() => show(key)}>{label}</button>)}
    </div>
    {filter === "recovery"
      ? <RecoveryAttempts currentUser={user} targetId={query.get("attempt")} />
      : <VisitHistory key={user.id + user.role} filter={filter} admin={admin} event={event} movement={movement}
          open={(kind, id) => show(filter, id, kind)} close={() => show(filter, undefined, undefined, true)} />}
  </section>;
}

function VisitHistory({ filter, admin, event, movement, open, close }: {
  filter: string; admin: boolean; event: string | null; movement: string | null;
  open: (kind: "event" | "movement", id: string) => void; close: () => void;
}) {
  const [query, setQuery] = React.useState("");
  const [from, setFrom] = React.useState("");
  const [to, setTo] = React.useState("");
  const [state, setState] = React.useState("");
  const deferred = React.useDeferredValue(query);
  const filters = new URLSearchParams();
  const movementList = movements.includes(filter);
  if (deferred.trim()) filters.set("q", deferred.trim());
  if (from) filters.set("from", from);
  if (to) filters.set("to", to);
  if (filter === "arrivals" || filter === "departures") {
    filters.set("direction", filter === "arrivals" ? "entry" : "exit");
    filters.set("decision", "granted");
  } else if (filter === "denied") filters.set("decision", "denied");
  else if (filter === "movements" && state) filters.set("category", state);
  else if (filter !== "all" && filter !== "movements") filters.set("category", filter);
  const history = useHistoryPage<AccessEvent | Movement>(
    movementList ? "/api/v1/access/movements/history" : "/api/v1/events/history", filters);
  const filtered = query || from || to || (state && filter === "movements");
  const id = event || movement;

  return <>
    <div className="history-filters" aria-label="Activity filters">
      <label>Search activity<input type="search" maxLength={120} value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Plate or source" /></label>
      <label>From<DateInput hint="Any date" type="date" value={from} onChange={(e) => setFrom(e.target.value)} /></label>
      <label>Before<DateInput hint="Any date" type="date" value={to} onChange={(e) => setTo(e.target.value)} /></label>
      {filter === "movements" && <label>Status<select value={state} onChange={(e) => setState(e.target.value)}>
        <option value="">All outcomes</option>
        {visitOutcomes.map((key) => <option key={key} value={key}>{outcomes[key].label}</option>)}
      </select></label>}
      {filtered && <button className="secondary-button" type="button" onClick={() => { setQuery(""); setFrom(""); setTo(""); setState(""); }}>Clear filters</button>}
      <button className="secondary-button" type="button" onClick={history.refresh} disabled={history.loading}><RefreshCw size={15} /> Refresh</button>
      {(from || to) && <p className="history-date-hint">Dates use the site timezone. Before excludes the selected date.</p>}
    </div>
    {history.newActivity && <button className="history-new-activity" type="button" onClick={history.refresh}>New activity available. Return to latest.</button>}
    {history.error && <ErrorState title="Activity unavailable" description={history.error} onRetry={history.refresh} retrying={history.loading} />}
    <div className="activity-feed">
      {history.items.map((item, index) => {
        const date = day.format(new Date(item.occurred_at));
        const showDay = !index || day.format(new Date(history.items[index - 1].occurred_at)) !== date;
        return <React.Fragment key={item.id}>
          {showDay && <h2>{date}</h2>}
          <VisitRow item={item} onClick={() => open("access_event_id" in item ? "movement" : "event", item.id)} />
        </React.Fragment>;
      })}
      {history.loading && <LoadingState label="Loading activity…" compact={!!history.items.length} />}
      {!history.loading && !history.error && !history.items.length && <EmptyState icon={Activity}
        label={filtered || filter !== "all" ? "No activity matches these filters." : "No activity recorded yet."} />}
      <HistoryPagination page={history} label="Activity" />
    </div>
    {id && <ActivityDetail key={`${event ? "event" : "movement"}:${id}`} id={id} kind={event ? "event" : "movement"} admin={admin}
      close={close} open={open} onFlag={history.refresh} />}
  </>;
}

function VisitRow({ item, onClick }: { item: AccessEvent | Movement; onClick: () => void }) {
  const movement = "access_event_id" in item;
  const status = outcomes[item.outcome] ?? outcomes.unknown;
  const Icon = item.outcome === "denied" ? Ban : item.direction === "entry" ? ArrowDownLeft :
    item.direction === "exit" ? ArrowUpRight : ScanLine;
  const direction = item.direction === "exit" ? "Departure" : item.direction === "entry" ? "Arrival" : "Camera reading";
  const context = item.outcome === "external" || item.outcome === "historical" ? direction : null;
  const visitor = !movement && visitorEventDisplayName(item);
  return <button className="activity-row" type="button" onClick={onClick} aria-haspopup="dialog">
    <time dateTime={item.occurred_at}>{time.format(new Date(item.occurred_at))}</time>
    <span className={`activity-icon ${status.tone}`}><Icon size={18} aria-hidden /></span>
    <span className="activity-subject"><strong>{visitor || item.registration_number || "Unknown vehicle"}</strong>
      {(visitor || context) && <small>{[visitor && item.registration_number, context].filter(Boolean).join(" · ")}</small>}</span>
    <span className="activity-indicators">
      {!movement && item.snapshot_url && <Camera size={15} aria-label="Snapshot available" />}
      {!movement && item.open_anomaly_count > 0 && <Badge tone="amber">{item.open_anomaly_count} {item.open_anomaly_count === 1 ? "alert" : "alerts"}</Badge>}
      {movement && item.reconciliation_required && <Badge tone="amber">Needs review</Badge>}
      <Badge tone={status.tone}>{isManualVisit(item) ? "Manual" : status.label}</Badge>
    </span>
    <ChevronRight size={17} aria-hidden />
  </button>;
}
