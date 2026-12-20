import type { AccessEvent, VisitOutcome } from "../../api/types";
import type { BadgeTone } from "../../ui/primitives";

export function isManualVisit(item: Pick<AccessEvent, "source" | "outcome">) {
  return item.outcome === "historical" && item.source === "operator_reported_backfill";
}

export const outcomes = {
  confirmed: { compact: "IN", label: "Arrival confirmed", tone: "green" },
  pending: { compact: "Pending", label: "Awaiting confirmation", tone: "blue" },
  failed: { compact: "Failed", label: "Entry failed", tone: "red" },
  denied: { compact: "Denied", label: "Access denied", tone: "red" },
  departure: { compact: "OUT", label: "Departure", tone: "gray" },
  historical: { compact: "History", label: "Historical", tone: "gray" },
  external: { compact: "External", label: "External", tone: "gray" },
  suppressed: { compact: "Skipped", label: "Suppressed", tone: "gray" },
  unknown: { compact: "Uncertain", label: "Outcome uncertain", tone: "gray" }
} satisfies Record<VisitOutcome, { compact: string; label: string; tone: BadgeTone }>;

// Movement is already labelled in the table. A departure records direction
// without asserting that an entry or a device command was verified.
export function activityStatus(item: Pick<AccessEvent, "source" | "outcome">): { label: string; tone: BadgeTone } {
  const status = outcomes[item.outcome] ?? outcomes.unknown;
  switch (item.outcome) {
    case "confirmed": return { label: "Confirmed", tone: status.tone };
    case "departure": return { label: "Recorded", tone: "blue" };
    case "historical": return { label: isManualVisit(item) ? "Manual" : status.label, tone: status.tone };
    case "pending":
    case "unknown": return { label: status.compact, tone: "amber" };
    case "failed":
    case "denied": return { label: status.compact, tone: status.tone };
    default: return status;
  }
}
