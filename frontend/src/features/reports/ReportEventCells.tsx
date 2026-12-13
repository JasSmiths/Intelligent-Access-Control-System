import { createPortal } from "react-dom";
import { Camera } from "lucide-react";
import { useAnchoredTooltip } from "../../ui/useAnchoredTooltip";
import type { ReportDurationInfo, ReportSnapshotEvent } from "../../api/reports";
import { formatSiteDate } from "./model";

export function ReportDurationCell({ duration }: { duration: ReportDurationInfo }) {
  const { open, trigger, tooltip } = useAnchoredTooltip<HTMLButtonElement>(Boolean(duration.tooltip));

  if (!duration.tooltip) {
    return <span className={`report-duration-value ${duration.tone ?? ""}`}>{duration.label}</span>;
  }

  return (
    <button
      {...trigger}
      className="report-duration-value interactive"
      type="button"
    >
      {duration.label}
      {open ? createPortal(
        <div {...tooltip} className="iacs-tooltip report-duration-tooltip">
          <strong>{duration.tooltip}</strong>
          {duration.tooltipDetail ? <span>{duration.tooltipDetail}</span> : null}
        </div>,
        document.body
      ) : null}
    </button>
  );
}

export function ReportSnapshotThumb({ event, timezone }: { event: ReportSnapshotEvent; timezone: string }) {
  const { open, trigger, tooltip } = useAnchoredTooltip<HTMLButtonElement>(Boolean(event.snapshot_url));

  if (!event.snapshot_url) {
    return (
      <span className="report-table-snapshot empty" aria-label="No snapshot available">
        <Camera size={14} />
      </span>
    );
  }

  return (
    <button
      {...trigger}
      aria-label={`Snapshot for ${event.registration_number}`}
      className="report-table-snapshot thumb"
      type="button"
    >
      <img alt="" loading="lazy" src={event.snapshot_url} />
      {open ? createPortal(
        <div {...tooltip} className="iacs-tooltip report-snapshot-tooltip">
          <img alt="" loading="lazy" src={event.snapshot_url} />
          <strong>{event.registration_number}</strong>
          <span>{event.snapshot_captured_at ? `Captured ${formatSiteDate(event.snapshot_captured_at, timezone)}` : `${event.type_label} at ${event.occurred_label ?? formatSiteDate(event.occurred_at, timezone)}`}</span>
        </div>,
        document.body
      ) : null}
    </button>
  );
}
