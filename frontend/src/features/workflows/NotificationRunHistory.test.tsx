import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { workflowApi } from "../../api/workflows";
import { NotificationRunHistory } from "./NotificationRunHistory";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });
it("shows preserved acceptance and each uncertain or unsent destination without offering replay", async () => {
  const read = vi.spyOn(workflowApi, "getNotificationRuns").mockResolvedValue([{
    id: "synthetic", queued_at: "2026-11-01T15:00:00Z", review_state: "open", status: "review_required", trigger_event: "vehicle.known_plate", review_reason: "provider_outcome_unknown",
    actions: [{ index: 0, accepted_any: true, partial_failure: true, review_required: true, destination_outcomes: [
      { target: "media_player.accepted", delivery: "accepted" }, { target: "media_player.uncertain", delivery: "unknown" },
      { target: "media_player.later", delivery: "not_sent" },
    ] }],
  }]);
  render(<NotificationRunHistory accountKey="synthetic-admin" />);
  expect(read).not.toHaveBeenCalled();
  const details = screen.getByText("Notification delivery history").parentElement as HTMLDetailsElement;
  details.open = true; fireEvent(details, new Event("toggle"));
  await screen.findByText(/At least one provider accepted · Partial failure · Delivery uncertain/);
  expect(screen.getByText("media_player.accepted: Accepted")).toBeInTheDocument();
  expect(screen.getByText("media_player.uncertain: Unknown")).toBeInTheDocument();
  expect(screen.getByText("media_player.later: Not Sent")).toBeInTheDocument();
  expect(screen.getByText(/Provider acceptance does not prove audible playback/)).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /send|retry|replay/i })).not.toBeInTheDocument();
});

it("pages through uncertain deliveries including reviewed and historical runs", async () => {
  const base = { id: "latest", queued_at: "2026-11-12T12:00:00Z", review_reason: null, review_state: null,
    actions: [], status: "provider_accepted", trigger_event: "authorized_entry" };
  const read = vi.spyOn(workflowApi, "getNotificationRuns").mockImplementation(async (offset, limit, reviewOnly) => {
    if (!reviewOnly) return [base];
    if (offset === 20) return [{ ...base, id: "old", status: "review_required" }];
    return Array.from({ length: limit }, (_, index) => ({ ...base, id: String(index), status: "review_required",
      review_state: index === 0 ? "reviewed" as const : "open" as const }));
  });
  render(<NotificationRunHistory accountKey="admin" />);
  const details = screen.getByText("Notification delivery history").parentElement as HTMLDetailsElement;
  details.open = true; fireEvent(details, new Event("toggle"));
  await screen.findByText("Provider Accepted");
  fireEvent.change(screen.getByRole("combobox"), { target: { value: "uncertain" } });
  await screen.findByText(/Reviewed · Original outcome unchanged/);
  expect(screen.getAllByRole("link")).toHaveLength(20);
  fireEvent.click(screen.getByRole("button", { name: "Older deliveries" }));
  await screen.findByText("Historical record");
  expect(screen.getByRole("link")).toHaveAttribute("href", "/api/v1/notifications/runs/old");
  expect(read).toHaveBeenLastCalledWith(20, 21, true, expect.objectContaining({ signal: expect.any(AbortSignal) }));
  fireEvent.click(screen.getByRole("button", { name: "Newer deliveries" }));
  await screen.findByText(/Reviewed · Original outcome unchanged/);
});
