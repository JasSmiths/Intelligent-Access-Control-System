import { Activity, RefreshCw } from "lucide-react";
import React from "react";
import type { HistoryVisit, Movement } from "../../api/activity";
import { visitOutcomes, type NavigateToView, type UserAccount } from "../../api/types";
import { useHistoryPage } from "../../lib/useHistoryPage";
import { HistoryPagination } from "../../ui/HistoryPagination";
import { DateInput, EmptyState, ErrorState, LoadingState, Toolbar } from "../../ui/primitives";
import { RecoveryAttempts } from "../missedExitRecovery/RecoveryAttempts";
import { ActivityDetail } from "./ActivityDetail";
import { ActivityTable } from "./ActivityTable";
import { outcomes } from "./outcome";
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
  const history = useHistoryPage<HistoryVisit | Movement>(
    movementList ? "/api/v1/access/movements/history" : "/api/v1/events/history", filters);
  const filtered = query || from || to || (state && filter === "movements");
  const id = event || movement;

  return <>
    <div className="history-filters" aria-label="Activity filters">
      <label>Search activity<input type="search" maxLength={120} value={query} onChange={(e) => setQuery(e.target.value)}
        placeholder={movementList ? "Plate or source" : "Name, plate, source"} /></label>
      <label>From<DateInput hint="Any date" type="date" value={from} onChange={(e) => setFrom(e.target.value)} /></label>
      <label>Before<DateInput hint="Any date" type="date" value={to} onChange={(e) => setTo(e.target.value)} /></label>
      {filter === "movements" && <label>Status<select value={state} onChange={(e) => setState(e.target.value)}>
        <option value="">All outcomes</option>
        {visitOutcomes.map((key) => <option key={key} value={key}>{outcomes[key].label}</option>)}
      </select></label>}
      {filtered && <button className="secondary-button" type="button" onClick={() => { setQuery(""); setFrom(""); setTo(""); setState(""); }}>Clear filters</button>}
      <button className="secondary-button activity-reload" type="button" aria-label="Refresh" onClick={history.refresh}
        disabled={history.loading}><RefreshCw size={15} /><span>Refresh</span></button>
      {(from || to) && <p className="history-date-hint">Dates use the site timezone. Before excludes the selected date.</p>}
    </div>
    {history.newActivity && <button className="history-new-activity" type="button" onClick={history.refresh}>New activity available. Return to latest.</button>}
    {history.error && <ErrorState title="Activity unavailable" description={history.error} onRetry={history.refresh} retrying={history.loading} />}
    <div className="activity-feed">
      {history.items.length > 0 && <ActivityTable items={history.items} movements={movementList} open={open} />}
      {history.loading && <LoadingState label="Loading activity…" compact={!!history.items.length} />}
      {!history.loading && !history.error && !history.items.length && <EmptyState icon={Activity}
        label={filtered || filter !== "all" ? "No activity matches these filters." : "No activity recorded yet."} />}
      <HistoryPagination page={history} label="Activity" />
    </div>
    {id && <ActivityDetail key={`${event ? "event" : "movement"}:${id}`} id={id} kind={event ? "event" : "movement"} admin={admin}
      close={close} open={open} onFlag={history.refresh} />}
  </>;
}
