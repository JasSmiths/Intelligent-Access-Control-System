import { beforeEach, vi } from "vitest";
import type { AccessEvent, ExpectedPresenceOverview, Person, PresenceSummary, Vehicle } from "../api/types";

function emptyReads() {
  const summary: PresenceSummary = {
    counts: { total: 0, present: 0, exited: 0, unknown: 0 }, tracked: 0,
    inside: { people: [], hidden: 0 }, exited_today: { people: [], hidden: 0 }
  };
  return { summary, expectedPresence: null as ExpectedPresenceOverview | null, events: [] as AccessEvent[],
    people: [] as Person[], vehicles: [] as Vehicle[] };
}

export const testReads = emptyReads();
beforeEach(() => Object.assign(testReads, emptyReads()));
vi.mock("../features/dashboard/reads", () => ({
  useDashboardReads: () => ({ ...testReads, error: "", refresh: vi.fn().mockResolvedValue(undefined) })
}));
vi.mock("../features/dashboard/useDashboardDirectory", () => ({
  useDashboardDirectory: () => ({ people: testReads.people, vehicles: testReads.vehicles,
    activeVehicleCount: testReads.vehicles.length, error: "", refresh: vi.fn().mockResolvedValue(undefined) })
}));
