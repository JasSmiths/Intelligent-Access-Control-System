import { api } from "./client";

export const HISTORY_PAGE_SIZE = 50;

export type HistoryPage<T> = {
  items: T[];
  cursor: string;
  next_cursor: string | null;
  as_of: string;
};

export function getHistory<T>(path: string, filters: URLSearchParams, cursor: string | null, signal?: AbortSignal) {
  const params = new URLSearchParams(filters);
  params.set("limit", String(HISTORY_PAGE_SIZE));
  if (cursor) params.set("cursor", cursor);
  return api.get<HistoryPage<T>>(`${path}?${params}`, { signal });
}
