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
