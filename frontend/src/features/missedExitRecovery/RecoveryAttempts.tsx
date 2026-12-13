import { useCoordinatedRead } from "../../lib/useCoordinatedRead";
import { isRecord } from "../../lib/format";
import type { RealtimeMessage } from "../../api/types";
import { useDirectoryOptions } from "../directory/reads";
import { RecoveryOwnerPicker } from "./RecoveryOwnerPicker";
import { RefreshCw, X } from "lucide-react";
import React from "react";
import { isAbortError } from "../../api/client";
import { missedExitRecoveryApi, type RecoveryAttempt, type RecoveryAttemptFilters, type RecoveryAttemptPage } from "../../api/missedExitRecovery";
import type { UserAccount } from "../../api/types";
import { formatDate } from "../../lib/format";
import { DateInput, Badge, LoadingState, PageButtons } from "../../ui/primitives";
import { filterDate, recoveryLabel, recoveryMethods, safeDiagnosticRows } from "./model";

function isRecoveryAccessEvent(event: RealtimeMessage) {
  return (event.type === "access_event.finalized" || event.type === "access_event.updated")
    && event.payload.has_recovery_attempt === true;
}
type TimedReceipt<T> = T & { refreshAt: number | null };
function receipt<T extends { next_expiry_in_ms?: number }>(result: T): TimedReceipt<T> {
  return { ...result, refreshAt: result.next_expiry_in_ms === undefined ? null : performance.now() + result.next_expiry_in_ms };
}

type Props = { targetId?: string | null; currentUser: UserAccount };
export function RecoveryAttempts(props: Props) {
  if (props.currentUser.role !== "admin") return <section className="view-stack"><div className="permission-state" role="alert">Administrator access required for Missed Exit Recovery.</div></section>;
  return <RecoveryAdminView {...props} />;
}
function RecoveryAdminView({ targetId }: Props) {
  const [draft, setDraft] = React.useState({ owner_id: "", registration_number: "", outcome: "", method: "", from_at: "", to_at: "" });
  const owners = useDirectoryOptions("people", draft.owner_id ? [draft.owner_id] : []);
  const [filters, setFilters] = React.useState<RecoveryAttemptFilters>({ offset: 0, limit: 25 });
  const [page, setPage] = React.useState<TimedReceipt<RecoveryAttemptPage> | null>(null);
  const [loading, setLoading] = React.useState(true);
  const [error, setError] = React.useState("");
  const [reload, setReload] = React.useState(0);
  const [selectedId, setSelectedId] = React.useState<string | null>(targetId ?? null);
  const triggerRef = React.useRef<HTMLButtonElement>(null);
  const detailsRef = React.useRef<HTMLElement>(null);
  const revealDetails = () => {
    detailsRef.current?.focus({ preventScroll: true });
    detailsRef.current?.scrollIntoView?.({ block: "start" });
  };
  React.useEffect(() => { triggerRef.current = null; setSelectedId(targetId ?? null); }, [targetId]);
  React.useLayoutEffect(() => {
    if (selectedId && triggerRef.current) revealDetails();
    if (!selectedId) triggerRef.current = null;
  }, [selectedId]);
  const readAttempts = React.useCallback(async (signal: AbortSignal) => {
    setLoading(true); setError("");
    try { const result = await missedExitRecoveryApi.attempts(filters, { signal }); if (!signal.aborted) setPage(receipt(result)); }
    catch (cause) { if (!signal.aborted && !isAbortError(cause)) setError(cause instanceof Error ? cause.message : "Unable to load recovery attempts"); throw cause; }
    finally { if (!signal.aborted) setLoading(false); }
  }, [filters, reload]);
  const refreshPage = useCoordinatedRead(readAttempts, (event) => isRecoveryAccessEvent(event)
    && (!filters.owner_id || filters.owner_id === event.payload.person_id)
    && (!filters.registration_number || filters.registration_number.replace(/ /g, "").toUpperCase() === event.payload.registration_number));
  useExpiry(page?.refreshAt, refreshPage);
  function applyFilters(event: React.FormEvent) {
    event.preventDefault();
    const from = filterDate(draft.from_at), to = filterDate(draft.to_at);
    if (from && to && from > to) { setError("From must be earlier than To."); return; }
    setPage(null); setSelectedId(null); setFilters({ ...draft, from_at: from, to_at: to, offset: 0, limit: filters.limit });
  }
  function movePage(offset: number) { setPage(null); setSelectedId(null); setFilters({ ...filters, offset }); }
  const offset = page?.offset ?? filters.offset ?? 0, limit = page?.limit ?? filters.limit ?? 25;
  return <section className="view-stack recovery-page">
    <section className="card recovery-list"><div className="toolbar"><h2>Recovery attempts</h2><button className="secondary-button" type="button" disabled={loading} onClick={() => setReload((value) => value + 1)}><RefreshCw size={15} /> Refresh attempts</button></div>
      <form onSubmit={applyFilters}><div className="recovery-fields attempt-filters">
        <RecoveryOwnerPicker filter page={owners} value={draft.owner_id}
          onChange={(owner_id) => setDraft({ ...draft, owner_id })} />
        <label className="field"><span>Plate filter</span><input value={draft.registration_number} onChange={(event) => setDraft({ ...draft, registration_number: event.target.value })} /></label>
        <label className="field"><span>Outcome filter</span><input value={draft.outcome} list="recovery-outcomes" placeholder="Exact outcome" onChange={(event) => setDraft({ ...draft, outcome: event.target.value })} /></label>
        <datalist id="recovery-outcomes">{["denied", "authorized", "awaiting_resident", "coalesced", "departure", "expired", "verified", "command_pending", "rejected"].map((outcome) => <option key={outcome} value={outcome}>{recoveryLabel(outcome)}</option>)}</datalist>
        <label className="field"><span>Method filter</span><select value={draft.method} onChange={(event) => setDraft({ ...draft, method: event.target.value })}><option value="">All methods</option>{recoveryMethods.map((method) => <option key={method} value={method}>{recoveryLabel(method)}</option>)}</select></label>
        <label className="field"><span>Attempts per page</span><select value={filters.limit ?? 25} onChange={(event) => { setPage(null); setSelectedId(null); setFilters({ ...filters, limit: Number(event.target.value), offset: 0 }); }}>{[25, 50, 100].map((size) => <option key={size} value={size}>{size}</option>)}</select></label>
        <label className="field"><span>From</span><DateInput hint="Any time" type="datetime-local" value={draft.from_at} onChange={(event) => setDraft({ ...draft, from_at: event.target.value })} /></label>
        <label className="field"><span>To</span><DateInput hint="Any time" type="datetime-local" value={draft.to_at} onChange={(event) => setDraft({ ...draft, to_at: event.target.value })} /></label>
        <button className="primary-button" type="submit">Apply filters</button>
      </div></form>
      {error ? <div className="auth-error" role="alert">{error}</div> : null}
      {loading && !page ? <LoadingState compact label="Loading recovery attempts…" /> : page ? <>
        <AttemptTable attempts={page.items} selected={selectedId} onView={(id, trigger) => {
          triggerRef.current = trigger;
          if (id === selectedId) revealDetails();
          else setSelectedId(id);
        }} />
        {!page.items.length ? <p className="empty-state">No recovery attempts match these filters.</p> : null}
        <div className="toolbar"><span role="status">{page.total ? `${offset + 1}–${Math.min(offset + page.items.length, page.total)} of ${page.total}` : "0 attempts"}</span><div className="recovery-pagination">
          <PageButtons loading={loading} className="secondary-button"
            previous={offset > 0 ? () => movePage(Math.max(0, offset - limit)) : undefined}
            next={offset + limit < page.total ? () => movePage(offset + limit) : undefined} />
        </div></div>
      </> : null}
    </section>
    {selectedId && (
      <section ref={detailsRef} tabIndex={-1} className="card attempt-detail" aria-label="Recovery attempt details">
        <div className="toolbar">
          <h2>Attempt details</h2>
          <button className="icon-button" type="button" aria-label="Close attempt details" onClick={() => {
            triggerRef.current?.focus();
            setSelectedId(null);
          }}><X size={18} /></button>
        </div>
        <RecoveryEvidence key={selectedId} selectedId={selectedId} reload={reload} />
      </section>
    )}
  </section>;
}

function AttemptTable({ attempts, selected, onView }: {
  attempts: RecoveryAttemptPage["items"];
  selected: string | null;
  onView: (id: string, trigger: HTMLButtonElement) => void;
}) {
  if (!attempts.length) return null;
  return (
    <table className="attempt-table" aria-label="Recovery attempts">
      <thead>
        <tr>
          <th scope="col">Occurred</th><th scope="col">Owner / plate</th><th scope="col">Method</th>
          <th scope="col">Outcome</th><th scope="col">Reason</th><th scope="col">Details</th>
        </tr>
      </thead>
      <tbody>{attempts.map(attempt => (
        <tr key={attempt.id}>
          <td data-label="Occurred"><time dateTime={attempt.occurred_at}>{formatDate(attempt.occurred_at)}</time></td>
          <td data-label="Owner / plate">
            {attempt.owner_name || "Unresolved owner"}<br /><strong>{attempt.registration_number}</strong>
          </td>
          <td data-label="Method">{recoveryLabel(attempt.method)}</td>
          <td data-label="Outcome"><Badge tone="gray">{recoveryLabel(attempt.outcome)}</Badge></td>
          <td data-label="Reason">{/^[a-z_]+$/.test(attempt.reason) ? recoveryLabel(attempt.reason) : attempt.reason}</td>
          <td>
            <button className="secondary-button" type="button" onClick={event => onView(attempt.id, event.currentTarget)}
              aria-label={`View recovery attempt ${attempt.registration_number} ${attempt.id}`}
              aria-expanded={selected === attempt.id}>View</button>
          </td>
        </tr>
      ))}</tbody>
    </table>
  );
}

// One timer per recorded expiry. Failures stay visible until a manual retry.
function useExpiry(deadline: number | null | undefined, refresh: () => Promise<void>) {
  React.useEffect(() => {
    if (deadline == null) return;
    const timer = window.setTimeout(() => void refresh().catch(() => undefined),
      Math.max(0, Math.ceil(deadline - performance.now())));
    return () => window.clearTimeout(timer);
  }, [deadline, refresh]);
}

export function RecoveryEvidence({ selectedId, reload = 0 }: { selectedId: string; reload?: number }) {
  const [detail, setDetail] = React.useState<TimedReceipt<RecoveryAttempt> | null>(null);
  const [detailError, setDetailError] = React.useState("");
  const readDetail = React.useCallback(async (signal: AbortSignal) => {
    setDetailError("");
    try { const result = await missedExitRecoveryApi.attempt(selectedId, { signal }); if (!signal.aborted) setDetail(receipt(result)); }
    catch (cause) { if (!signal.aborted && !isAbortError(cause)) setDetailError(cause instanceof Error ? cause.message : "Unable to load attempt details"); throw cause; }
  }, [selectedId, reload]);
  const currentDetail = selectedId === detail?.id ? detail : null;
  const refreshDetail = useCoordinatedRead(readDetail, (event) => {
    if (!currentDetail) return isRecoveryAccessEvent(event);
    if (isRecoveryAccessEvent(event)) return event.payload.person_id === currentDetail.owner_id;
    if (event.type !== "audit.log.created") return false;
    const log = isRecord(event.payload.log) ? event.payload.log : event.payload;
    return log.target_entity === "NotificationRun" && typeof log.target_id === "string"
      && [currentDetail.notification.delivery_id, currentDetail.notification.apology_delivery_id,
        currentDetail.notification.expiry_delivery_id].includes(log.target_id);
  }, Boolean(selectedId));
  useExpiry(currentDetail?.refreshAt, refreshDetail);
  return <>
    {detailError ? <div className="auth-error" role="alert">{detailError}</div> : null}
    {currentDetail ? <RecoveryAttemptDetails attempt={currentDetail} /> : !detailError ? <LoadingState compact label="Loading attempt details…" /> : null}
  </>;
}

export function RecoveryAttemptDetails({ attempt }: { attempt: RecoveryAttempt }) {
  return <div className="recovery-details">
    <dl className="recovery-summary"><dt>Outcome</dt><dd>{recoveryLabel(attempt.outcome)}</dd><dt>Reason</dt><dd>{attempt.reason}</dd><dt>Method</dt><dd>{recoveryLabel(attempt.method)}</dd><dt>Attempt</dt><dd>{attempt.id}</dd><dt>Original conflicting event</dt><dd>{attempt.event_id ? <a href={`/activity?event=${encodeURIComponent(attempt.event_id)}`}>{attempt.event_id}</a> : "None"}</dd><dt>Recovery event</dt><dd>{attempt.recovery_event_id ? <a href={`/activity?event=${encodeURIComponent(attempt.recovery_event_id)}`}>{attempt.recovery_event_id}</a> : "None"}</dd><dt>Saga</dt><dd>{attempt.saga_id || "None"}</dd><dt>Physical command evidence</dt><dd>{attempt.command_id ? <a href={`/settings/command-history?command=${encodeURIComponent(attempt.command_id)}`}>{attempt.command_id}</a> : "No command recorded"}</dd><dt>Duration</dt><dd>{attempt.duration_ms === null ? "Not recorded" : `${attempt.duration_ms} ms`}</dd><dt>Policy version</dt><dd>{attempt.policy_version}</dd></dl>
    <h3>Checks</h3><DiagnosticRows value={attempt.checks} />
    <h3>Notification lifecycle</h3><dl className="recovery-summary"><dt>Status</dt><dd>{recoveryLabel(attempt.notification.status || "not_requested")}</dd><dt>Expires</dt><dd>{attempt.notification.expires_at ? formatDate(attempt.notification.expires_at) : "None"}</dd><dt>Action received</dt><dd>{attempt.notification.action_at ? formatDate(attempt.notification.action_at) : "None"}</dd><dt>Delivery</dt><dd>{attempt.notification.delivery_id || "None"}</dd></dl>
    {attempt.notification.canonical_attempt_id ? <p>Coalesced with <a href={`/activity?filter=recovery&attempt=${encodeURIComponent(attempt.notification.canonical_attempt_id)}`}>canonical attempt {attempt.notification.canonical_attempt_id}</a>{attempt.notification.canonical_outcome ? ` · ${recoveryLabel(attempt.notification.canonical_outcome)}` : ""}{attempt.notification.canonical_reason ? ` · ${attempt.notification.canonical_reason}` : ""}</p> : null}
    <h4>Notification delivery</h4><p className="field-hint">Delivered counts describe provider acceptance. They do not prove the resident saw the notification. Action received records the separate iOS action.</p>
    <DiagnosticRows value={Object.fromEntries(Object.entries(attempt.notification).filter(([key]) => /^(approval|apology|expiry)_/.test(key) && !key.endsWith("_id")))} />
    {attempt.notification.apology_delivery_id ? <p>Apology delivery: {attempt.notification.apology_delivery_id}</p> : null}
    <h3>Decision and command timeline</h3><p className="field-hint">A recovery decision or provider acceptance alone does not verify physical gate movement. Review the command verification stage.</p>
    {attempt.timeline.length ? <ol className="recovery-timeline">{attempt.timeline.map((entry, index) => <li key={`${entry.at}:${entry.stage}:${index}`}><div><time>{formatDate(entry.at)}</time> · <strong>{recoveryLabel(entry.stage)}</strong> · {recoveryLabel(entry.status)}</div><p>{entry.reason}</p>{entry.details ? <DiagnosticRows value={entry.details} /> : null}</li>)}</ol> : <p>No timeline entries recorded.</p>}
  </div>;
}
function DiagnosticRows({ value }: { value: Record<string, unknown> }) {
  const rows = safeDiagnosticRows(value);
  return rows.length ? <dl className="recovery-summary">{rows.map((row) => <React.Fragment key={row.label}><dt>{row.label}</dt><dd>{row.value}</dd></React.Fragment>)}</dl> : <p className="muted">No safe diagnostic values recorded.</p>;
}
