import { expect, test, type Page } from "playwright/test";

const now = "2026-10-07T12:00:00Z";
const vehicle = { id: "vehicle", registration_number: "AB12 CDE", make: "Ford", model: "Original model", color: "Blue", description: "", is_active: true, person_id: null, person_ids: [], owners: [], owner: null, schedule_id: null, schedule: null, vehicle_photo_url: null };
const person = { id: "person", first_name: "Ada", last_name: "Resident", display_name: "Ada Resident", group_id: null, group: null, category: null, schedule_id: null, schedule: null, vehicles: [], is_active: true, profile_photo_url: null, garage_door_entity_ids: [], home_assistant_presence_input_boolean_entity_ids: [] };
const event = { id: "event", registration_number: "AB12 CDE", direction: "entry", decision: "granted", confidence: .98, occurred_at: now, outcome: "confirmed", open_anomaly_count: 0, anomaly_count: 0, visitor_name: null, snapshot_url: null, movement_saga: null };

async function fixtures(page: Page, initialDirectoryFailure?: "people" | "vehicles", failGroupsAfterChange = true, role = "admin") {
  const unexpected: string[] = [];
  let changed = false;
  let authenticated = true;
  let authReads = 0;
  let closeStream: (code: number) => void = () => { throw new Error("Stream not connected"); };
  let directoryUnavailable = Boolean(initialDirectoryFailure);
  let connected = false;
  let send: (type: string, payload: Record<string, unknown>) => void = () => { throw new Error("Fixture stream has not connected"); };
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (request.method() !== "GET") { unexpected.push(`${request.method()} ${url.pathname}`); await route.abort("blockedbyclient"); return; }
    if (directoryUnavailable && url.pathname === `/api/v1/${initialDirectoryFailure}`) { await route.fulfill({ status: 503, json: { detail: "Synthetic directory outage" } }); return; }
    if (changed && failGroupsAfterChange && url.pathname === "/api/v1/groups") { await route.fulfill({ status: 503, json: { detail: "Synthetic unrelated groups outage" } }); return; }
    let body: unknown;
    switch (url.pathname) {
      case "/api/v1/auth/status": authReads += 1; body = { setup_required: false, authenticated, user: authenticated ? { id: "fixture-admin", username: "fixture-admin", first_name: "Alex", last_name: "Operator", full_name: "Alex Operator", role, is_active: true, preferences: { sidebarCollapsed: false } } : null }; break;
      case "/api/v1/people": body = { items: [{ ...person, display_name: changed ? "Ada Updated" : person.display_name }], total: 1, next_cursor: null }; break;
      case "/api/v1/vehicles": body = { items: [{ ...vehicle, model: changed ? "Updated model" : vehicle.model }], total: 1, next_cursor: null }; break;
      case "/api/v1/events": body = [event]; break;
      case "/api/v1/events/history": body = { items: [{ ...event, id: url.searchParams.has("cursor") ? "older" : "event", registration_number: url.searchParams.has("cursor") ? "OLDER" : changed ? "LATEST" : "ORIGINAL" }], cursor: url.searchParams.get("cursor") ?? "first", next_cursor: url.searchParams.has("cursor") ? null : "older", as_of: now }; break;
      case "/api/v1/maintenance/status": body = { is_active: false, enabled_by: null, enabled_at: null, source: null, reason: null, duration_seconds: 0, duration_label: null }; break;
      case "/api/v1/integrations/gate/status": body = { configured: false, connected: false, gate_entity_id: null, default_media_player: null, last_gate_state: "unknown", garage_door_entities: [] }; break;
      case "/api/v1/groups": case "/api/v1/schedules": case "/api/v1/alerts": case "/api/v1/settings": body = []; break;
      default: unexpected.push(`GET ${url.pathname}`); await route.abort("blockedbyclient"); return;
    }
    await route.fulfill({ json: body });
  });
  // This intercepted socket has no server connection; every event is synthetic.
  await page.routeWebSocket("**/*", (socket) => {
    connected = true;
    closeStream = (code) => socket.close({ code, reason: "Synthetic server closure" });
    send = (type, payload) => socket.send(JSON.stringify({ type, payload, created_at: now }));
    socket.onMessage((raw) => {
      const request = JSON.parse(String(raw));
      if (request.type === "client.ping") send("connection.pong", { id: request.payload.id });
    });
  });
  return {
    unexpected,
    recoverDirectory: () => { directoryUnavailable = false; },
    async disconnect() { await expect.poll(() => connected).toBe(true); changed = true; closeStream(1013); },
    revoke: () => { authenticated = false; closeStream(1008); },
    authReads: () => authReads,
    async update(type: string, payload: Record<string, unknown> = {}) {
      await expect.poll(() => connected).toBe(true);
      changed = true;
      send(type, payload);
    }
  };
}

async function filterArrivals(page: Page) {
  const selected = page.waitForRequest((request) => {
    const { pathname, searchParams } = new URL(request.url());
    return pathname === "/api/v1/events/history" && searchParams.get("decision") === "granted" && searchParams.get("direction") === "entry";
  });
  const picker = page.getByRole("combobox", { name: "Activity view" });
  const tab = page.getByRole("button", { name: "Arrivals", exact: true });
  await expect(picker.or(tab)).toBeVisible();
  if (await picker.isVisible()) await picker.selectOption("arrivals");
  else await tab.click();
  await selected;
}

for (const viewport of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
  test(`people refresh from committed realtime updates despite another read failing at ${viewport.width}px`, async ({ page }, testInfo) => {
    const fixture = await fixtures(page);
    await page.setViewportSize(viewport);
    await page.goto("/people");
    const group = page.locator(".directory-group-header").first();
    await expect(group).toBeVisible();
    if (await group.getAttribute("aria-expanded") === "false") await group.click();
    await expect(page.getByRole("button", { name: "Edit person Ada Resident" })).toBeVisible();
    await fixture.update("audit.log.created", { log: { action: "person.update" } });
    await expect(page.getByRole("button", { name: "Edit person Ada Updated" })).toBeVisible({ timeout: 10_000 });
    await page.screenshot({ path: testInfo.outputPath(`people-realtime-${viewport.width}.png`), fullPage: true });
    expect(fixture.unexpected).toEqual([]);
  });

  test(`vehicle information refresh preserves the open dirty editor at ${viewport.width}px`, async ({ page }, testInfo) => {
    const fixture = await fixtures(page);
    await page.setViewportSize(viewport);
    await page.goto("/vehicles");
    const group = page.locator(".directory-group-header").first();
    await expect(group).toBeVisible();
    if (await group.getAttribute("aria-expanded") === "false") await group.click();
    const row = page.getByRole("button", { name: "Edit vehicle AB12 CDE" });
    await expect(row).toContainText("Original model");
    await row.click();
    await page.getByLabel("Friendly description").fill("My retained draft");
    await fixture.update("vehicle_information.updated", { vehicle_id: vehicle.id });
    await expect(row).toContainText("Updated model", { timeout: 10_000 });
    await expect(page.getByRole("dialog")).toBeVisible();
    await expect(page.getByLabel("Friendly description")).toHaveValue("My retained draft");
    await expect(page.getByLabel("Vehicle Model")).toHaveValue("Original model");
    await page.screenshot({ path: testInfo.outputPath(`vehicle-draft-realtime-${viewport.width}.png`), fullPage: true });
    expect(fixture.unexpected).toEqual([]);
  });

  test(`Activity retains page two and offer the latest filtered activity at ${viewport.width}px`, async ({ page }, testInfo) => {
    const fixture = await fixtures(page);
    await page.setViewportSize(viewport);
    await page.goto("/events");
    await filterArrivals(page);
    await expect(page.locator(".activity-feed").getByText("ORIGINAL", { exact: true })).toBeVisible();
    await page.getByRole("button", { name: "Next page", exact: true }).click();
    await expect(page.locator(".activity-feed").getByText("OLDER", { exact: true })).toBeVisible();
    await fixture.update("access_event.finalized", { event_id: "latest" });
    const activity = page.getByRole("button", { name: "New activity available. Return to latest." });
    await expect(activity).toBeVisible({ timeout: 10_000 });
    await expect(page.locator(".activity-feed").getByText("OLDER", { exact: true })).toBeVisible();
    await expect(page).toHaveURL(/\/activity\?filter=arrivals$/);
    await activity.click();
    await expect(page.locator(".activity-feed").getByText("LATEST", { exact: true })).toBeVisible();
    await expect(activity).toHaveCount(0);
    await page.screenshot({ path: testInfo.outputPath(`events-realtime-${viewport.width}.png`), fullPage: true });
    expect(fixture.unexpected).toEqual([]);
  });
}

test("an updated access event refreshes filtered history without resetting its filter", async ({ page }) => {
  const fixture = await fixtures(page);
  await page.goto("/events");
  await filterArrivals(page);
  await expect(page.locator(".activity-feed").getByText("ORIGINAL", { exact: true })).toBeVisible();
  await fixture.update("access_event.updated", { ...event, event_id: event.id, resource_revision: 2, anomaly_count: 1 });
  await expect(page.locator(".activity-feed").getByText("LATEST", { exact: true })).toBeVisible({ timeout: 10_000 });
  await expect(page).toHaveURL(/\/activity\?filter=arrivals$/);
  expect(fixture.unexpected).toEqual([]);
});

for (const kind of ["people", "vehicles"] as const) {
  test(`${kind} distinguishes an initial failed page from empty results and recovers locally`, async ({ page }) => {
    const fixture = await fixtures(page, kind);
    await page.goto(`/${kind}`);
    const failure = page.getByRole("alert").filter({ hasText: `${kind === "people" ? "People" : "Vehicles"} data unavailable` });
    await expect(failure).toContainText("Synthetic directory outage");
    await expect(page.getByRole("button", { name: kind === "people" ? "Add Person" : "Add Vehicle", exact: true })).toBeDisabled();
    await expect(page.getByText(`No ${kind} match this view`, { exact: true })).toHaveCount(0);
    fixture.recoverDirectory();
    await failure.getByRole("button", { name: "Try again" }).click();
    await expect(failure).toHaveCount(0);
    await expect(page.getByRole("button", { name: kind === "people" ? "Add Person" : "Add Vehicle", exact: true })).toBeEnabled();
    expect(fixture.unexpected).toEqual([]);
  });
}


test("server overflow closure reconnects and refreshes current directory data", async ({ page }) => {
  const fixture = await fixtures(page, undefined, false);
  await page.goto("/people");
  const group = page.locator(".directory-group-header").first();
  await expect(group).toBeVisible();
  if (await group.getAttribute("aria-expanded") === "false") await group.click();
  await expect(page.getByRole("button", { name: "Edit person Ada Resident" })).toBeVisible();
  await fixture.disconnect();
  await expect(page.getByRole("button", { name: "Edit person Ada Updated" })).toBeVisible();
  await expect.poll(() => fixture.unexpected).toEqual([]);
  await expect(page.getByRole("button", { name: "Refresh", exact: true })).toHaveAccessibleDescription(/Live|Data refreshed/);
  expect(fixture.unexpected).toEqual([]);
});

test("server authority loss revalidates the session and leaves the protected screen", async ({ page }) => {
  const fixture = await fixtures(page);
  await page.goto("/people");
  await expect(page.locator(".directory-group-header").first()).toBeVisible();
  await fixture.update("audit.log.created", { action: "person.update" });
  fixture.revoke();
  await expect(page.getByRole("button", { name: /sign in/i })).toBeVisible();
  await expect.poll(fixture.authReads).toBeGreaterThanOrEqual(2);
  expect(fixture.unexpected).toEqual([]);
});

for (const role of ["standard", "admin"]) {
  for (const width of [390, 1440]) {
    test(`the ${role} visit stays open through verification and alert resolution at ${width}px`, async ({ page }, testInfo) => {
      await page.setViewportSize({ width, height: 830 });
      const fixture = await fixtures(page, undefined, false, role);
      const admin = role === "admin";
      let reads = 0;
      let confirmed = false;
      let uncertain = false;
      let reviewed = false;
      await page.route("**/api/v1/events/event", async route => {
        expect(route.request().method()).toBe("GET");
        reads++;
        await route.fulfill({ json: {
          ...event, source: "Gate camera", outcome: confirmed ? "confirmed" : "pending",
          anomaly_count: 1, open_anomaly_count: reviewed ? 0 : 1,
          activity: {
            title: confirmed ? "Ada arrived" : "Ada · Awaiting confirmation",
            steps: [
              { kind: "recognition", tone: "confirmed", text: "The camera recognised the vehicle." },
              { kind: "recovery", tone: "information", text: "An earlier departure was missing from the records." },
              { kind: "recovery", tone: "confirmed", text: admin ? "Phone location confirmed the return." : "The return was confirmed." },
              { kind: "access", tone: "confirmed", text: "Entry was authorised." },
              confirmed ? { kind: "gate", tone: "confirmed", text: "Main gate was confirmed open or opening." } :
                { kind: "gate", tone: "pending", text: "Main gate opening is awaiting confirmation." },
              ...(confirmed ? [
                { kind: "garage", tone: "information", text: "Garage opening was prevented by its schedule." },
                { kind: "presence", tone: "confirmed", text: "Presence was updated to inside." }
              ] : [{ kind: "presence", tone: "pending", text: "Presence is waiting for admission confirmation." }]),
              reviewed ? { kind: "alert", tone: "information", text: "1 alert was resolved." } :
                { kind: "alert", tone: "pending", text: "1 open alert needs attention." },
              ...(admin && uncertain ? [reviewed
                ? { kind: "notification", tone: "information", text: "Notification reviewed. Delivery remains uncertain." }
                : { kind: "notification", tone: "pending", text: "A notification outcome needs review." }] : []),
            ],
          },
          ...(admin ? { evidence: [{ kind: "notification", label: "Entry notification", id: "receipt",
            value: uncertain ? "Delivery uncertain · 0 accepted · 0 failed" : "queued · 0 accepted · 0 failed" }] } : {}),
        } });
      });
      await page.goto(admin ? "/activity?event=event" : "/activity?event=event&movement=private&filter=movements");
      const detail = page.getByRole("dialog");
      await expect(detail.getByText("Main gate opening is awaiting confirmation.")).toBeVisible();
      if (admin) {
        await detail.getByText("Technical evidence").click();
        await expect(detail.getByRole("link", { name: "Open receipt" })).toHaveAttribute("href", "/api/v1/notifications/runs/receipt");
      } else {
        await expect(page.locator(".activity-picker option")).toHaveCount(5);
        await expect(detail).not.toContainText(/Technical evidence|phone|notification|receipt/i);
      }
      await expect(detail.getByText("1 open alert needs attention.")).toBeVisible();
      const initial = reads;
      confirmed = true;
      await fixture.update("audit.log.created", { action: "access_device.command.verified" });
      await fixture.update("garage_door.open_skipped");
      await fixture.update("access_event.updated", admin ? { id: "event" } : {});
      await expect(detail.getByText("Main gate was confirmed open or opening.")).toBeVisible({ timeout: 10000 });
      await expect(detail.getByText("Garage opening was prevented by its schedule.")).toBeVisible();
      expect(reads).toBe(initial + 1);
      if (admin) {
        uncertain = true;
        await fixture.update("audit.log.created", { log: { action: "notification.delivery.checkpoint" } });
        await expect(detail.getByText("A notification outcome needs review.")).toBeVisible({ timeout: 10000 });
        await expect(detail.getByText("Delivery uncertain · 0 accepted · 0 failed")).toBeVisible();
        expect(reads).toBe(initial + 2);
      }
      reviewed = true;
      await fixture.update("alerts.updated");
      await expect(detail.getByText("1 alert was resolved.")).toBeVisible({ timeout: 10000 });
      await expect(detail.getByText("1 open alert needs attention.")).toHaveCount(0);
      expect(reads).toBe(initial + (admin ? 3 : 2));
      await expect(detail.getByText(admin ? "Phone location confirmed the return." : "The return was confirmed.")).toBeVisible();
      if (admin) {
        await expect(detail.getByText("Notification reviewed. Delivery remains uncertain.")).toBeVisible();
        await expect(detail.getByText("Delivery uncertain · 0 accepted · 0 failed")).toBeVisible();
      } else await expect(detail).not.toContainText(/Technical evidence|phone|notification|receipt/i);
      await page.screenshot({ path: testInfo.outputPath(`visit-${role}-${width}.png`), animations: "disabled" });
      expect(fixture.unexpected).toEqual([]);
    });
  }
}
