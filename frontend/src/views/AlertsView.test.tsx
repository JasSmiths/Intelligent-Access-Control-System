import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import type { Anomaly } from "../api/types";
import { AlertsView } from "./AlertsView";

const alert = (id: string, message: string): Anomaly => ({
  id, grouped: false, type: "outside_schedule", severity: "warning",
  status: "open", message, registration_number: "TEST123", count: 1, local_date: null,
  created_at: "2026-09-28T12:00:00Z", first_seen_at: "2026-09-28T12:00:00Z",
  last_seen_at: "2026-09-28T12:00:00Z", resolved_at: null, resolved_by_user_id: null,
  resolved_by: null, resolution_note: null, snapshot_url: null,
});

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it.each([1, 3])("removes a resolved dashboard-linked group from %i open alerts", async (count) => {
  Object.defineProperty(HTMLElement.prototype, "scrollIntoView", { value: vi.fn(), configurable: true });
  const memberId = "d882ffcb-4a35-4c77-bda5-fb8c1b0bab31";
  const member = { ...alert(memberId, "Unauthorised Plate, Access Denied"), type: "unauthorized_plate" };
  const group = { ...member, id: "group:unauthorized_plate:2026-10-05:TEST123",
    grouped: true, representative_id: memberId, member_hash: "reviewed-members", count: 1, local_date: "2026-10-05" };
  const others = Array.from({ length: count - 1 }, (_, index) => alert(`other-${index}`, `Other alert ${index}`));
  let resolved = false;
  const fetcher = vi.fn(async (path: string, options?: RequestInit) => {
    if (path.startsWith("/api/v1/alerts/history?")) {
      const status = new URL(path, "http://localhost").searchParams.get("status");
      const updated = resolved ? { ...member, status: "resolved" } : group;
      return new Response(JSON.stringify({
        items: status === "resolved" ? (resolved ? [updated] : [])
          : status === "all" ? [updated, ...others] : resolved ? others : [group, ...others],
        next_cursor: null, as_of: "2026-10-05T12:00:00Z",
      }));
    }
    if (path === "/api/v1/alerts/groups/confirmation") return new Response(JSON.stringify({
      confirmation_token: "reviewed-group", count: 1,
    }));
    if (path === "/api/v1/alerts/action" && options?.method === "PATCH") {
      resolved = JSON.parse(options.body as string).action === "resolve";
      return new Response(JSON.stringify({ updated: 1, alert_ids: [memberId] }));
    }
    if (path === `/api/v1/alerts/${memberId}`) return new Response(JSON.stringify({
      ...member, status: resolved ? "resolved" : "open", resolved_at: resolved ? "2026-10-05T12:01:00Z" : null,
    }));
    throw new Error(`Unexpected URL: ${path}`);
  });
  vi.stubGlobal("fetch", fetcher);
  const refreshAlerts = vi.fn().mockResolvedValue(undefined);
  render(<AlertsView refreshAlerts={refreshAlerts} targetId={memberId} />);
  fireEvent.click((await screen.findAllByRole("button", { name: "Resolve" }))[0]);
  fireEvent.click(screen.getByRole("button", { name: "Resolve Alert" }));
  await waitFor(() => expect(fetcher.mock.calls.map(([path]) => path)).toContain(`/api/v1/alerts/${memberId}`));
  await waitFor(() => expect(screen.queryByText(member.message)).not.toBeInTheDocument());
  expect(screen.queryByRole("button", { name: "Reopen" })).not.toBeInTheDocument();
  expect(screen.queryAllByRole("button", { name: "Resolve" })).toHaveLength(count - 1);
  expect(screen.queryByText("Showing the selected alert from outside this page.")).not.toBeInTheDocument();
  expect(refreshAlerts).toHaveBeenCalledOnce();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(fetcher.mock.calls.map(([path]) => path)).toContain(`/api/v1/alerts/${memberId}`);
  expect(fetcher.mock.calls.map(([path]) => path)).not.toContain(`/api/v1/alerts/${encodeURIComponent(group.id)}`);
  const action = fetcher.mock.calls.find(([path]) => path === "/api/v1/alerts/action");
  expect(JSON.parse(action![1]!.body as string)).toMatchObject({
    group_id: group.id, action: "resolve", confirmation_token: "reviewed-group",
  });

  fireEvent.click(screen.getByRole("tab", { name: "Resolved" }));
  await screen.findByRole("button", { name: "Reopen" });
  fireEvent.click(screen.getByRole("tab", { name: "All" }));
  await screen.findByRole("button", { name: "Reopen" });
  fireEvent.click(screen.getByRole("tab", { name: "Resolved" }));
  fireEvent.click(await screen.findByRole("button", { name: "Reopen" }));
  await waitFor(() => expect(screen.queryByRole("button", { name: "Reopen" })).not.toBeInTheDocument());
  expect(screen.queryByRole("button", { name: "Resolve" })).not.toBeInTheDocument();
  expect(screen.queryByText(member.message)).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("tab", { name: "Open" }));
  await waitFor(() => expect(screen.getAllByRole("button", { name: "Resolve" })).toHaveLength(count));
});

it("loads a second older alert from same-route search navigation", async () => {
  Object.defineProperty(HTMLElement.prototype, "scrollIntoView", { value: vi.fn(), configurable: true });
  const fetcher = vi.fn(async (path: string) => {
    if (path.startsWith("/api/v1/alerts/history?")) return new Response(JSON.stringify({
      items: [], next_cursor: null, as_of: "2026-09-28T12:00:00Z",
    }));
    if (path === "/api/v1/alerts/id-1") return new Response(JSON.stringify(alert("id-1", "First alert")));
    if (path === "/api/v1/alerts/id-2") return new Response(JSON.stringify(alert("id-2", "Second alert")));
    throw new Error(`Unexpected URL: ${path}`);
  });
  vi.stubGlobal("fetch", fetcher);
  const props = { refreshAlerts: async () => undefined };
  const { rerender } = render(<AlertsView {...props} targetId={null} />);
  await waitFor(() => expect(screen.getByText("No alerts recorded yet.")).toBeInTheDocument());
  rerender(<AlertsView {...props} targetId="id-1" />);
  await screen.findByText("First alert");
  rerender(<AlertsView {...props} targetId="id-2" />);
  await screen.findByText("Second alert");
  expect(screen.queryByText("First alert")).not.toBeInTheDocument();
  expect(fetcher.mock.calls.map(([path]) => path)).toContain("/api/v1/alerts/id-2");
});

it("supports keyboard navigation through status tabs and associates the result panel", async () => {
  const fetcher = vi.fn(async () => new Response(JSON.stringify({
    items: [], next_cursor: null, as_of: "2026-10-04T12:00:00Z",
  })));
  vi.stubGlobal("fetch", fetcher);
  render(<AlertsView refreshAlerts={async () => undefined} targetId={null} />);
  await screen.findByText("No alerts recorded yet.");

  const open = screen.getByRole("tab", { name: "Open" });
  const resolved = screen.getByRole("tab", { name: "Resolved" });
  const all = screen.getByRole("tab", { name: "All" });
  open.focus();
  fireEvent.keyDown(open, { key: "ArrowRight" });
  expect(resolved).toHaveFocus();
  expect(resolved).toHaveAttribute("aria-selected", "true");
  expect(open).toHaveAttribute("tabindex", "-1");
  expect(screen.getByRole("tabpanel", { name: "Resolved" })).toHaveAttribute("id", resolved.getAttribute("aria-controls"));

  fireEvent.keyDown(resolved, { key: "End" });
  expect(all).toHaveFocus();
  fireEvent.keyDown(all, { key: "ArrowRight" });
  expect(open).toHaveFocus();
  fireEvent.keyDown(open, { key: "ArrowLeft" });
  expect(all).toHaveFocus();
  fireEvent.keyDown(all, { key: "Home" });
  expect(open).toHaveFocus();
  await screen.findByText("No alerts recorded yet.");
});

it("limits delivery receipts and review controls to Admin and only resolves the incident", async () => {
  const incident = { ...alert("incident", "A notification needs review."), type: "operational", notification_run_id: "run" };
  const fetcher = vi.fn(async (path: string, init?: RequestInit) => {
    if (path.includes("/alerts/history?")) return Response.json({ items: [incident], next_cursor: null, as_of: incident.created_at });
    if (path === "/api/v1/alerts/action" && init?.method === "PATCH") return Response.json({ updated: 1 });
    throw new Error("Unexpected request");
  });
  vi.stubGlobal("fetch", fetcher);
  const props = { refreshAlerts: vi.fn(async () => undefined), targetId: null };
  const { rerender } = render(<AlertsView {...props} />);
  await screen.findByText(incident.message);
  expect(screen.queryByRole("link")).toBeNull();
  expect(screen.queryByRole("button", { name: "Review" })).toBeNull();
  rerender(<AlertsView {...props} admin />);
  expect(screen.getByRole("link", { name: "View delivery receipt" })).toHaveAttribute("href", "/api/v1/notifications/runs/run");
  fireEvent.click(screen.getByRole("button", { name: "Review" }));
  expect(screen.getByText(/No message will be sent/)).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Mark reviewed" }));
  await waitFor(() => expect(props.refreshAlerts).toHaveBeenCalledOnce());
  const writes = fetcher.mock.calls.filter(([, init]) => init?.method === "PATCH");
  expect(writes).toHaveLength(1);
  expect(JSON.parse(String(writes[0][1]?.body))).toEqual({ alert_ids: ["incident"], action: "resolve", note: null });
  expect(fetcher.mock.calls.every(([path]) => path.startsWith("/api/v1/alerts/"))).toBe(true);
});

it("focuses an older group member once and cancels obsolete detail reads", async () => {
  Object.defineProperty(HTMLElement.prototype, "scrollIntoView", { value: vi.fn(), configurable: true });
  const group = { ...alert("group:unauthorized_plate:2026-10-05:TEST123", "Camera at gate"),
    grouped: true, representative_id: "latest", type: "unauthorized_plate", count: 4 };
  let pending: AbortSignal | null | undefined;
  const fetcher = vi.fn((path: string, options?: RequestInit) => {
    if (path.startsWith("/api/v1/alerts/history?")) return Promise.resolve(Response.json({
      items: [group], next_cursor: null, as_of: "2026-10-05T12:00:00Z",
    }));
    if (path === "/api/v1/alerts/old") {
      pending = options?.signal;
      return new Promise<Response>((_resolve, reject) =>
        pending?.addEventListener("abort", () => reject(new DOMException("Cancelled", "AbortError"))));
    }
    if (path === "/api/v1/alerts/earlier") return Promise.resolve(Response.json(group));
    throw new Error("Unexpected request " + path);
  });
  vi.stubGlobal("fetch", fetcher);
  const refreshAlerts = vi.fn();
  const { rerender } = render(<AlertsView refreshAlerts={refreshAlerts} targetId="old" />);
  await waitFor(() => expect(pending).toBeTruthy());
  rerender(<AlertsView refreshAlerts={refreshAlerts} targetId="earlier" />);
  await waitFor(() => expect(screen.getByRole("article")).toHaveFocus());
  expect(pending?.aborted).toBe(true);
  expect(screen.queryByText(/outside this page/)).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});
