import { api } from "./client";
import type { AccessEvent, MovementSagaSummary, VisitOutcome } from "./types";

export type HistoryVisit = AccessEvent & { person_name: string | null; vehicle_description?: string };

type ActivityRecord = {
  kind: "movement" | "gate" | "target" | "garage" | "audit" | "notification" | "recovery";
  id: string;
  label: string;
  value: string;
};

export type Visit = AccessEvent & {
  activity: {
    title: string;
    steps: {
      kind: "recognition" | "direction" | "access" | "recovery" | "gate" | "garage" | "presence" | "notification" | "alert";
      text: string;
      tone: "information" | "confirmed" | "pending" | "failure";
    }[];
    related_event_id: string | null;
    related_label: string | null;
  };
  evidence?: ActivityRecord[];
};

export type Movement = MovementSagaSummary & {
  id: string;
  outcome: VisitOutcome;
  source: string;
  access_event_id: string | null;
  registration_number: string | null;
  direction: string | null;
  decision: string | null;
  occurred_at: string;
  explanation?: string;
  state_history?: { state: string; detail?: string }[];
  gate_commands?: { id: string; state: string; reason: string; gate_state: string | null }[];
};

export const activityApi = {
  visit: (id: string, signal: AbortSignal) =>
    api.get<Visit>(`/api/v1/events/${encodeURIComponent(id)}`, { signal }),
  movement: (id: string, signal: AbortSignal) =>
    api.get<Movement>(`/api/v1/access/movements/${encodeURIComponent(id)}`, { signal }),
  flag: (id: string) => api.post<MovementSagaSummary>(`/api/v1/access/movements/${encodeURIComponent(id)}/reconciliation-required`, {
    reason: "Operator flagged this movement for review in Activity."
  }),
};
