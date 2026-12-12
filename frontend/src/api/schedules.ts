import { api, type ApiRequestOptions } from "./client";
import { confirmedDelete, confirmedPatch, confirmedPost } from "./confirmed";
import type { Schedule } from "./types";

type ScheduleDependencyItem = {
  id: string;
  name: string;
  kind: string;
  entity_id?: string | null;
  registration_number?: string | null;
  owner?: string | null;
};

export type ScheduleDependencies = {
  people: ScheduleDependencyItem[];
  vehicles: ScheduleDependencyItem[];
  doors: ScheduleDependencyItem[];
  next_cursor: string | null;
};

export type SchedulePayload = Pick<Schedule, "name" | "description" | "time_blocks">;

export const schedulesApi = {
  dependencies(id: string, options: ApiRequestOptions = {}, cursor?: string) {
    const params = cursor ? `?${new URLSearchParams({ cursor })}` : "";
    return api.get<ScheduleDependencies>(`/api/v1/schedules/${id}/dependencies${params}`, options);
  },
  async save(payload: SchedulePayload, schedule?: Schedule | null): Promise<Schedule> {
    const target = { target_entity: "Schedule", target_id: schedule?.id, target_label: payload.name,
      reason: schedule ? "Update access schedule" : "Create access schedule" };
    return schedule
      ? confirmedPatch<Schedule>(`/api/v1/schedules/${schedule.id}`, "schedule.update", { ...payload, schedule_id: schedule.id }, target, payload)
      : confirmedPost<Schedule>("/api/v1/schedules", "schedule.create", payload, target);
  },
  async delete(schedule: Schedule): Promise<void> {
    await confirmedDelete(`/api/v1/schedules/${schedule.id}`, "schedule.delete", { schedule_id: schedule.id }, {
      target_entity: "Schedule", target_id: schedule.id, target_label: schedule.name, reason: "Delete access schedule"
    });
  }
};
