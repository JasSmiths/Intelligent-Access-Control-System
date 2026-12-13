import React from "react";
import { notificationRunReceiptUrl, workflowApi, type NotificationRunReceipt } from "../../api/workflows";
import { formatDate, titleCase } from "../../lib/format";
import { useCoordinatedRead } from "../../lib/useCoordinatedRead";
import { notificationRunEventMatches } from "./invalidation";

const PAGE_SIZE = 20;

export function NotificationRunHistory({ accountKey }: { accountKey: string }) {
  const [open, setOpen] = React.useState(false);
  return <details className="card delivery-history" onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary>Notification delivery history</summary>
    {open && <DeliveryHistory key={accountKey} />}
  </details>;
}

function DeliveryHistory() {
  const [reviewOnly, setReviewOnly] = React.useState(false);
  const [offset, setOffset] = React.useState(0);
  const [runs, setRuns] = React.useState<NotificationRunReceipt[]>([]);
  const [error, setError] = React.useState("");
  const [loading, setLoading] = React.useState(true);
  const read = React.useCallback(async (signal: AbortSignal) => {
    setLoading(true);
    try {
      const next = await workflowApi.getNotificationRuns(offset, PAGE_SIZE + 1, reviewOnly, { signal });
      if (!signal.aborted) { setRuns(next); setError(""); }
    } catch (failure) {
      if (!signal.aborted) setError(failure instanceof Error ? failure.message : "Unable to read delivery history.");
      throw failure;
    } finally {
      if (!signal.aborted) setLoading(false);
    }
  }, [offset, reviewOnly]);
  const refresh = useCoordinatedRead(read, notificationRunEventMatches);
  function show(next: number) {
    setRuns([]); setError(""); setOffset(next);
  }
  return <section className="run-history" aria-label="Notification deliveries">
    <p>Provider acceptance does not prove audible playback or that a person received an alert. Open problems are listed in Alerts.</p>
    <div className="history-filters">
      <label>Delivery history
        <select value={reviewOnly ? "uncertain" : "all"} onChange={(e) => { show(0); setReviewOnly(e.target.value === "uncertain"); }}>
          <option value="all">All deliveries</option><option value="uncertain">Uncertain deliveries</option>
        </select>
      </label>
      <button type="button" className="secondary-button" disabled={loading} onClick={() => void refresh().catch(() => undefined)}>Refresh notification history</button>
    </div>
    {error && <p role="alert">{error} Delivery is not established by a failed history read.</p>}
    {!error && !runs.length && <p>{loading ? "Loading deliveries…" : "No matching deliveries."}</p>}
    <ol className="run-records" start={offset + 1}>{runs.slice(0, PAGE_SIZE).map((run) => <li key={run.id}>
      <div className="run-record-title"><strong>{run.status === "review_required" ? "Delivery uncertain" : titleCase(run.status)}</strong><span>{titleCase(run.trigger_event)}</span><time dateTime={run.queued_at}>{formatDate(run.queued_at)}</time></div>
      {run.review_state === "open" ? <p>Open in Alerts</p> : run.review_state === "reviewed" ? <p>Reviewed · Original outcome unchanged</p> :
        run.status === "review_required" && <p>Historical record</p>}
      {run.review_reason && <p>{titleCase(run.review_reason)}</p>}
      <a href={notificationRunReceiptUrl(run.id)} target="_blank" rel="noreferrer">View delivery receipt</a>
      {run.actions.map((action) => <div className="run-destinations" key={action.index}>
        <p>Action {action.index + 1} · {action.accepted_any ? "At least one provider accepted" : "No recorded provider acceptance"}{action.partial_failure && " · Partial failure"}{action.review_required && " · Delivery uncertain"}</p>
        <ul>{action.destination_outcomes.map((target, index) => <li key={`${target.target}:${index}`}>{target.target}: {titleCase(target.delivery)}</li>)}</ul>
      </div>)}
    </li>)}</ol>
    {(offset > 0 || runs.length > PAGE_SIZE) && <div className="history-pagination">
      <button type="button" className="secondary-button" disabled={loading || !offset} onClick={() => show(offset - PAGE_SIZE)}>Newer deliveries</button>
      <span>Page {offset / PAGE_SIZE + 1}</span>
      <button type="button" className="secondary-button" disabled={loading || runs.length <= PAGE_SIZE || offset >= 10000}
        onClick={() => show(offset + PAGE_SIZE)}>Older deliveries</button>
    </div>}
  </section>;
}
