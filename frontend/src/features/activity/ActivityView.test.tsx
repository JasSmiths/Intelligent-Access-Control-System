import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import type { UserAccount } from "../../api/types";
import { ActivityView } from "./ActivityView";

const view = (id?: string) => <ActivityView search={id ? `?event=${id}` : ""} navigate={vi.fn()} user={{role:"standard"} as UserAccount} />;

const event = (id: string, registration_number: string) => ({
  activity: { title: registration_number, steps: [{ kind: "access", text: "Entry was authorised.", tone: "confirmed" }] },
  id, resource_revision: 0, registration_number, direction: "entry", decision: "granted", confidence: .9,
  source: "synthetic", occurred_at: "2026-09-28T12:00:00Z", timing_classification: "normal",
  outcome: "confirmed", open_anomaly_count: 0, anomaly_count: 0, person_name: null, visitor_pass_id: null, visitor_name: null, visitor_pass_mode: null,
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
    { ...base, decision: "denied", outcome: "denied", anomaly_count: 1, vehicle_description: "Blue Ford Transit" },
    { ...base, id: "2", registration_number: "LEGACY", outcome: "unknown" },
    { ...base, id: "3", registration_number: "SUCCESS", anomaly_count: 3, open_anomaly_count: 1 }
  ];
  const fetcher = vi.fn(async (_path: string) => Response.json({ items, next_cursor: null, as_of: base.occurred_at }));
  vi.stubGlobal("fetch", fetcher);
  render(<ActivityView search="?movement=private&filter=movements" navigate={vi.fn()} user={{ role: "standard" } as UserAccount} />);
  const denied = await screen.findByRole("button", { name: /DENIED/ });
  expect(denied).toHaveAccessibleName(/DENIED Blue Ford Transit.*Access attempt Denied/);
  expect(denied.querySelector("strong")).toHaveTextContent("DENIED");
  expect(denied.querySelector("small")).toHaveTextContent("Blue Ford Transit");
  expect(denied).not.toHaveAccessibleName(/confirmed|alert/i);
  const legacy = screen.getByRole("button", { name: /LEGACY/ });
  expect(legacy).toHaveAccessibleName(/Uncertain/);
  expect(legacy.querySelector("small")).toBeNull();
  expect(screen.getByRole("button", { name: /SUCCESS/ })).toHaveAccessibleName(/Arrival Confirmed 1 alert/);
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
  expect(row).toHaveAccessibleName(direction === "entry" ? /Arrival Manual/ : /Departure Manual/);
  expect(screen.getByRole("button", { name: /CAMERA2/ })).toHaveAccessibleName(/Historical/);
  (await screen.findByText("Technical evidence")).click();
  expect(await screen.findByText(manual.source)).toBeInTheDocument();
  expect(screen.queryByText(/confidence/)).toBeNull();
});

it("pairs each movement with its own status and searches by name on the server", async () => {
  const items = [
    { ...event("1", "REG1"), direction: "exit", outcome: "departure", person_name: "Robin Hill" },
    { ...event("2", "REG2"), outcome: "pending", visitor_name: "Guest: Jo Lake" },
    { ...event("3", "REG3"), outcome: "failed" },
    { ...event("4", "REG4"), outcome: "external", direction: "exit" },
    { ...event("5", "REG5"), outcome: "suppressed", direction: null }
  ];
  const fetcher = vi.fn(async (path: string) => Response.json({
    items: path.includes("q=Sam") ? [{ ...event("6", "REG6"), person_name: "Sam Stone" }] : items,
    next_cursor: null
  }));
  vi.stubGlobal("fetch", fetcher);
  render(view());
  const table = within(await screen.findByRole("table", { name: "Visits" }));
  expect(table.getByRole("button", { name: /Robin Hill REG1.*Departure Recorded/ })).toBeVisible();
  expect(table.getByRole("button", { name: /Jo Lake REG2.*Arrival Pending/ })).not.toHaveTextContent("Guest:");
  expect(table.getByRole("button", { name: /REG3.*Arrival Failed/ })).toBeVisible();
  expect(table.getByRole("button", { name: /REG4.*Departure External/ })).toBeVisible();
  expect(table.getByRole("button", { name: /REG5.*Camera reading Suppressed/ })).toBeVisible();
  expect(table.queryByRole("button", { name: /View photo/ })).toBeNull();
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "Sam" } });
  await screen.findByText("Sam Stone");
  expect(fetcher.mock.calls.every(([path]) => path.startsWith("/api/v1/events/history?"))).toBe(true);
});

it("previews only the chosen photo, handles an expired snapshot and clears it on an account change", async () => {
  const item = { ...event("1", "REG1"), person_name: "Robin Hill", snapshot_url: "/snapshot-1", snapshot_captured_at: "2026-09-28T11:59:58Z" };
  const navigate = vi.fn();
  const fetcher = vi.fn(async () => Response.json({ items: [item], next_cursor: null }));
  vi.stubGlobal("fetch", fetcher);
  const { rerender } = render(<ActivityView user={{ id: "first", role: "standard" } as UserAccount} search="" navigate={navigate} />);
  const button = await screen.findByRole("button", { name: /View photo for REG1/ });
  expect(screen.queryByAltText("Snapshot for REG1")).toBeNull();
  fireEvent.click(button);
  expect(screen.getByRole("dialog", { name: "Robin Hill · REG1" })).toBeVisible();
  expect(screen.getByText(/Captured/)).toHaveAttribute("datetime", item.snapshot_captured_at);
  fireEvent.error(screen.getByAltText("Snapshot for REG1"));
  expect(screen.getByRole("alert")).toHaveTextContent("unavailable");
  fireEvent.click(screen.getByRole("button", { name: "Try again" }));
  fireEvent.load(screen.getByAltText("Snapshot for REG1"));
  expect(screen.getByRole("img")).toHaveAttribute("src", item.snapshot_url);
  expect(navigate).not.toHaveBeenCalled();
  expect(fetcher).toHaveBeenCalledTimes(1);
  rerender(view());
  expect(screen.queryByRole("dialog")).toBeNull();
  await screen.findByText("Robin Hill");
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
