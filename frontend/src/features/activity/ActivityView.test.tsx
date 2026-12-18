import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import type { UserAccount } from "../../api/types";
import { ActivityView } from "./ActivityView";

const view = (id?: string) => <ActivityView search={id ? `?event=${id}` : ""} navigate={vi.fn()} user={{role:"standard"} as UserAccount} />;

const event = (id: string, registration_number: string) => ({
  activity: { title: registration_number, steps: [{ kind: "access", text: "Entry was authorised.", tone: "confirmed" }] },
  id, resource_revision: 0, registration_number, direction: "entry", decision: "granted", confidence: .9,
  source: "synthetic", occurred_at: "2026-09-28T12:00:00Z", timing_classification: "normal",
  outcome: "confirmed", open_anomaly_count: 0, anomaly_count: 0, visitor_pass_id: null, visitor_name: null, visitor_pass_mode: null,
  external_admission_mode: null, external_admission_source: null, snapshot_url: null,
  snapshot_captured_at: null, snapshot_bytes: null, snapshot_width: null, snapshot_height: null,
  snapshot_camera: null, movement_saga: null,
});

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("opens older direct results when the target changes within the same route", async () => {
  const fetcher = vi.fn(async (path: string) => {
    if (path.startsWith("/api/v1/events/history?")) return new Response(JSON.stringify({
      items: [], next_cursor: null, as_of: "2026-09-28T12:00:00Z",
    }));
    if (path === "/api/v1/events/id-1") return new Response(JSON.stringify(event("id-1", "FIRST11")));
    if (path === "/api/v1/events/id-2") return new Response(JSON.stringify(event("id-2", "SECOND22")));
    throw new Error(`Unexpected URL: ${path}`);
  });
  vi.stubGlobal("fetch", fetcher);
  const { rerender } = render(view());
  await waitFor(() => expect(screen.getByText("No activity recorded yet.")).toBeInTheDocument());
  rerender(view("id-1"));
  await screen.findByText("FIRST11");
  rerender(view("id-2"));
  await screen.findByText("SECOND22");
  expect(screen.queryByText("FIRST11")).not.toBeInTheDocument();
  expect(fetcher.mock.calls.map(([path]) => path)).toContain("/api/v1/events/id-2");
});

it("uses the recorded outcome and only counts open issues, even on completed movements", async () => {
  const base = { ...event("1", "DENIED"), movement_saga: { state: "completed", presence_committed: true } };
  const items = [
    { ...base, decision: "denied", outcome: "denied", anomaly_count: 1 },
    { ...base, id: "2", registration_number: "LEGACY", outcome: "unknown" },
    { ...base, id: "3", registration_number: "SUCCESS", anomaly_count: 3, open_anomaly_count: 1 }
  ];
  const fetcher = vi.fn(async (_path: string) => Response.json({ items, next_cursor: null, as_of: base.occurred_at }));
  vi.stubGlobal("fetch", fetcher);
  render(<ActivityView search="?movement=private&filter=movements" navigate={vi.fn()} user={{ role: "standard" } as UserAccount} />);
  const denied = await screen.findByRole("button", { name: /DENIED/ });
  expect(denied).toHaveTextContent("Access denied");
  expect(denied).not.toHaveTextContent(/confirmed|alert/i);
  expect(screen.getByRole("button", { name: /LEGACY/ })).toHaveTextContent("Outcome uncertain");
  expect(screen.getByRole("button", { name: /SUCCESS/ })).toHaveTextContent("1 alertArrival confirmed");
  expect(screen.getAllByRole("option").map(option => option.textContent)).toEqual(
    ["All visits", "Arrivals", "Departures", "Denied", "Needs attention"]);
  expect(fetcher.mock.calls.every(([path]) => path.startsWith("/api/v1/events/history?"))).toBe(true);
});

it.each(["entry", "exit"])("distinguishes a manually recorded %s from camera history", async (direction) => {
  const manual = { ...event("1", "MANUAL1"), direction, source: "operator_reported_backfill", outcome: "historical" };
  const camera = { ...manual, id: "2", registration_number: "CAMERA2", source: "unifi_protect_restart_backfill" };
  vi.stubGlobal("fetch", async (path: string) => Response.json(path.includes("history") ?
    { items: [manual, camera], next_cursor: null } : manual));
  render(<ActivityView search="?event=1" navigate={vi.fn()} user={{ role: "admin" } as UserAccount} />);
  const row = await screen.findByRole("button", { name: /MANUAL1/ });
  expect(row).toHaveTextContent(direction === "entry" ? "Arrival" : "Departure");
  expect(row).toHaveTextContent("Manual");
  expect(screen.getByRole("button", { name: /CAMERA2/ })).toHaveTextContent("Historical");
  (await screen.findByText("Technical evidence")).click();
  expect(await screen.findByText(manual.source)).toBeInTheDocument();
  expect(screen.queryByText(/confidence/)).toBeNull();
});

it("discards Admin evidence if the role changes while the same visit is open", async () => {
  const item = event("1", "EXAMPLE");
  const fetcher = vi.fn(async (path: string) => Response.json(path.includes("history") ? { items: [], next_cursor: null } :
    { ...item, evidence: [{ kind: "notification", id: "receipt", label: "Delivery", value: "Review" }] }));
  vi.stubGlobal("fetch", fetcher);
  const { rerender } = render(<ActivityView search="?event=1" navigate={vi.fn()} user={{ role: "admin" } as UserAccount} />);
  (await screen.findByText("Technical evidence")).click();
  expect(await screen.findByRole("link", { name: "Open receipt" })).toHaveAttribute("href", "/api/v1/notifications/runs/receipt");
  rerender(view("1"));
  expect(screen.queryByText("Technical evidence")).toBeNull();
  await screen.findByText("EXAMPLE");
  expect(screen.queryByText("Delivery")).toBeNull();
});
