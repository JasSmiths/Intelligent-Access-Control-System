import reportPreviewContract from "../src/api/fixtures/reportPreview.generated.json" with { type: "json" };
import type { RecoveryAttempt } from "../src/api/missedExitRecovery";
import { expect, test, type Page, type WebSocketRoute } from "playwright/test";

const now = "2026-09-23T10:30:00Z";
const account = (role: "admin" | "standard") => ({ id: `fixture-${role}`, username: role, first_name: "Alex", last_name: "Operator", full_name: "Alex Operator", role, is_active: true, preferences: { sidebarCollapsed: false }, profile_photo_data_url: null });
const group = { id: "group-1", name: "Residents", category: "family", subtype: null, description: "Site residents", person_count: 1 };
const vehicle = { id: "vehicle-1", registration_number: "AB12 CDE", make: "Ford", model: "Focus", color: "blue", description: "Family car", is_active: true, person_id: "person-1", person_ids: ["person-1"], owners: ["Ada Resident"], owner: "Ada Resident", schedule_id: "schedule-1", schedule: "Weekday access", vehicle_photo_data_url: null, vehicle_photo_url: null };
const person = { id: "person-1", first_name: "Ada", last_name: "Resident", display_name: "Ada Resident", group_id: "group-1", group: "Residents", category: "family", schedule_id: "schedule-1", schedule: "Weekday access", vehicles: [vehicle], is_active: true, profile_photo_data_url: null, profile_photo_url: null, garage_door_entity_ids: [], home_assistant_presence_input_boolean_entity_ids: [] };
const blocks = Object.fromEntries(Array.from({ length: 7 }, (_, day) => [String(day), day < 5 ? [{ start: "08:00", end: "18:00" }] : []]));
const schedule = { id: "schedule-1", name: "Weekday access", description: "Work hours", time_blocks: blocks };
const event = { id: "event-1", outcome: "confirmed", open_anomaly_count: 0, registration_number: "AB12 CDE", direction: "entry", decision: "granted", confidence: .98, source: "lpr", occurred_at: now, timing_classification: "on_time", anomaly_count: 0, visitor_pass_id: null, visitor_name: null, snapshot_url: null, movement_saga: null };
const movement = { id: "movement-1", outcome: "confirmed", source: "lpr", state: "pending", access_event_id: "event-1", registration_number: "AB12 CDE", direction: "entry", decision: "granted", occurred_at: now, gate_command_required: true, presence_committed: true, reconciliation_required: false, failure_detail: null, updated_at: now, gate_commands: [], intent_payload: { source: "synthetic fixture" }, decision_payload: { decision: "granted" }, state_history: [{ state: "observed", detail: "Synthetic recorded observation" }] };
const pass = { id: "pass-1", visitor_name: "Sam Visitor", pass_type: "one-time", visitor_phone: null, expected_time: now, window_minutes: 30, valid_from: null, valid_until: null, window_start: now, window_end: "2026-09-23T11:00:00Z", status: "scheduled", creation_source: "manual", source_reference: null, created_by_user_id: null, created_by: null, arrival_time: null, departure_time: null, number_plate: null, vehicle_make: null, vehicle_colour: null, duration_on_site_seconds: null, duration_human: null, arrival_event_id: null, departure_event_id: null, telemetry_trace_id: null, created_at: now, updated_at: now };

function history(items: unknown[]) { return { items, cursor: "first", next_cursor: null, as_of: now }; }

async function installFixtures(page: Page, role: "admin" | "standard" = "admin", onSocket: (socket: WebSocketRoute) => void = socket => socket.close()) {
  const unexpected: string[] = [];
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (request.method() !== "GET") { unexpected.push(`${request.method()} ${path}`); await route.abort("blockedbyclient"); return; }
    let body: unknown;
    switch (path) {
      case "/api/v1/auth/status": body = { setup_required: false, authenticated: true, user: account(role) }; break;
      case "/api/v1/presence/summary": body = { counts: { total: 0, present: 0, exited: 0, unknown: 0 }, tracked: 0, inside: { people: [], hidden: 0 }, exited_today: { people: [], hidden: 0 } }; break;
      case "/api/v1/presence/expected-today/summary": body = { date: "2026-09-23", timezone: "Europe/London", generated_at: now, count: 0, hidden: 0, learning: false, coverage: { regular_candidates: 0, learned_candidates: 0, learning_population: 0, ratio: 0 }, people: [] }; break;
      case "/api/v1/events": body = [event]; break;
      case "/api/v1/events/history": body = history([event]); break;
      case "/api/v1/events/event-1": body = {
        ...event, snapshot_url: "/api/v1/events/event-1/snapshot",
        activity: {
          title: "Ada Resident arrived", steps: [
            { kind: "recognition", tone: "confirmed", text: "The camera recognised the vehicle." },
            { kind: "recovery", tone: "information", text: "An earlier departure was missing from the records." },
            { kind: "recovery", tone: "confirmed", text: role === "admin" ? "Phone location confirmed the return." : "The return was confirmed." },
            { kind: "access", tone: "confirmed", text: "Entry was authorised." },
            { kind: "gate", tone: "confirmed", text: "Main gate was confirmed open or opening." },
            { kind: "garage", tone: "information", text: "Garage opening was prevented by its schedule." },
            { kind: "presence", tone: "confirmed", text: "Presence was updated to inside." },
          ]
        },
        ...(role === "admin" ? { evidence: [
          { kind: "movement", id: movement.id, label: "Movement", value: "verified" },
          { kind: "garage", id: "garage-123", label: "Garage", value: "outside schedule" },
          { kind: "audit", id: "audit-123", label: "movement.admission.finalized", value: "success" }
        ] } : {})
      }; break;
      case "/api/v1/access/movements/history": {
        const { intent_payload, decision_payload, state_history, ...summary } = movement;
        body = history([summary]); break;
      }
      case "/api/v1/access/movements/movement-1": body = movement; break;
      case "/api/v1/alerts": body = []; break;
      case "/api/v1/alerts/history": body = history([]); break;
      case "/api/v1/people": body = { items: [person], total: 1, next_cursor: null }; break;
      case "/api/v1/vehicles": body = { items: [vehicle], total: 1, next_cursor: null }; break;
      case "/api/v1/groups": body = [group]; break;
      case "/api/v1/schedules": body = [schedule]; break;
      case "/api/v1/schedules/schedule-1/dependencies":
        body = new URL(request.url()).searchParams.has("cursor")
          ? { people: [], vehicles: [{ id: vehicle.id, name: vehicle.registration_number, kind: "vehicle", registration_number: vehicle.registration_number, owner: person.display_name }], doors: [], next_cursor: null }
          : { people: [{ id: person.id, name: person.display_name, kind: "person" }], vehicles: [], doors: [], next_cursor: "fixture-page-2" };
        break;
      case "/api/v1/visitor-passes": body = [pass]; break;
      case "/api/v1/integrations/gate/status": body = { configured: false, connected: false, gate_entity_id: null, default_media_player: null, last_gate_state: "unknown", garage_door_entities: [] }; break;
      case "/api/v1/integrations/gate/commands": body = { items: [], next_cursor: null }; break;
      case "/api/v1/missed-exit-recovery/attempts": body = { items: [], total: 0, offset: 0, limit: 25 }; break;
      case "/api/v1/integrations/home-assistant/status": body = { configured: false, connected: false }; break;
      case "/api/v1/integrations/unifi-protect/status": body = { configured: false, connected: false, realtime_connected: false }; break;
      case "/api/v1/integrations/unifi-protect/cameras": body = { cameras: [] }; break;
      case "/api/v1/integrations/home-assistant/entities": body = { cover_entities: [] }; break;
      case "/api/v1/integrations/home-assistant/recovery-trackers": body = { trackers: [], mapping: null, status: "unavailable", reason: "not_configured" }; break;
      case "/api/v1/integrations/esphome/entities": body = { cover_entities: [] }; break;
      case "/api/v1/access-devices": body = []; break;
      case "/api/v1/maintenance/status": body = { is_active: false, enabled_by: null, enabled_at: null, source: null, reason: null, duration_seconds: 0, duration_label: null }; break;
      case "/api/v1/settings": body = []; break;
      case "/api/v1/settings/security/auth-secret": body = { source: "generated", environment: "test", file_path: "", rotation_required: false, ui_rotation_available: false, detail: "Managed in fixture" }; break;
      case "/api/v1/diagnostics/lpr-zone-shadow": body = { observations: [] }; break;
      case "/api/v1/reports/context": body = { site_timezone: "Europe/London", now }; break;
      case "/api/v1/users": body = [account("admin")]; break;
      case "/api/v1/automations/catalog": body = { triggers: [], conditions: [], actions: [], variables: [], users: [], garage_doors: [], notification_rules: [], mock_context: {} }; break;
      case "/api/v1/automations/rules": body = []; break;
      case "/api/v1/notifications/catalog": body = { triggers: [], conditions: [], actions: [], variables: [], integrations: [], actionable_notifications: [], gate_malfunction_stages: [], mock_context: {} }; break;
      case "/api/v1/notifications/rules": body = []; break;
      case "/api/v1/telemetry/investigation-filters": body = { site_timezone: "Europe/London", devices: [], automations: [], schedules: [], integrations: [], categories: [], severities: [], outcomes: [], triggers: [], actors: [] }; break;
      case "/api/v1/telemetry/investigation-overview": body = { site_timezone: "Europe/London", resolved_range: {}, recent_problems: [], incomplete_runs: [], repeated_problems: [], important_activity: [] }; break;
      case "/api/v1/telemetry/activity": body = { items: [], next_cursor: null, site_timezone: "Europe/London", resolved_range: {}, partial: false }; break;
      case "/api/v1/search": body = [{ id: "person-1", type: "person", label: "Ada Resident", subtitle: "Person", filter_value: "Ada", target: { view: "people" }, preview: { title: "Ada Resident", body: null, badges: ["Person"], facts: [] } }]; break;
      default: unexpected.push(`GET ${path}`); await route.fulfill({ status: 501, contentType: "application/json", body: JSON.stringify({ detail: "Unexpected fixture request" }) }); return;
    }
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
  });
  await page.routeWebSocket("**/*", onSocket);
  return unexpected;
}

test("keeps alert filters level and contained across themes and viewport sizes", async ({ page }, testInfo) => {
  const unexpected = await installFixtures(page);
  await page.goto("/alerts");
  await expect(page.getByRole("tab", { name: "Open", exact: true })).toBeVisible();
  for (const theme of ["light", "dark"]) {
    await page.evaluate((value) => { document.documentElement.dataset.theme = value; }, theme);
    for (const [width, height] of [[1680, 900], [1280, 800], [981, 640], [979, 640], [768, 1024], [721, 800], [720, 800], [390, 844], [280, 640], [640, 360]]) {
      await page.setViewportSize({ width, height });
      const controls = await page.locator(".alert-status-tabs, .alerts-search, .alerts-controls select, .alerts-controls input[type=date]").evaluateAll((elements) => elements.map((element) => {
        const rect = element.getBoundingClientRect();
        return { height: rect.height, top: rect.top, left: rect.left, right: rect.right };
      }));
      expect(controls).toHaveLength(6);
      for (const control of controls) {
        expect(control.height, `${theme} ${width}px control height`).toBeCloseTo(40, 0);
        expect(control.left).toBeGreaterThanOrEqual(0);
        expect(control.right).toBeLessThanOrEqual(width);
      }
      if (width === 1680) {
        expect(Math.max(...controls.map((control) => control.top)) - Math.min(...controls.map((control) => control.top))).toBeLessThanOrEqual(1);
      }
      if (width <= 360) {
        const dates = await page.locator(".alerts-controls input[type=date]").evaluateAll((inputs) => inputs.map((input) => input.getBoundingClientRect().width));
        expect(Math.min(...dates)).toBeGreaterThanOrEqual(140);
      }
      const placeholder = await page.getByRole("textbox", { name: "Search alerts" }).evaluate((input) => getComputedStyle(input, "::placeholder").color);
      expect(placeholder).not.toBe("rgba(0, 0, 0, 0)");
      expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
      await page.screenshot({ path: testInfo.outputPath(`alert-filters-${theme}-${width}x${height}.png`), animations: "disabled" });
    }
  }
  await page.getByRole("combobox", { name: "Filter by severity" }).selectOption("warning");
  await expect(page.getByRole("combobox", { name: "Filter by severity" })).toHaveValue("warning");
  await page.getByRole("button", { name: "Clear filters" }).click();
  await expect(page.getByRole("combobox", { name: "Filter by severity" })).toHaveValue("all");
  expect(unexpected).toEqual([]);
});

for (const alertCount of [1, 3]) {
test(`removes a dashboard-linked group from ${alertCount} open alerts after resolving`, async ({ page }, testInfo) => {
  const unexpected = await installFixtures(page);
  if (alertCount > 1) await page.setViewportSize({ width: 390, height: 844 });
  const memberId = "d882ffcb-4a35-4c77-bda5-fb8c1b0bab31";
  const member = {
    id: memberId, grouped: false, type: "unauthorized_plate",
    severity: "warning", status: "open", message: "Unauthorised Plate, Access Denied",
    registration_number: "TEST123", count: 1, local_date: null,
    created_at: now, first_seen_at: now, last_seen_at: now, resolved_at: null,
    resolved_by_user_id: null, resolved_by: null, resolution_note: null, snapshot_url: null
  };
  const groupAlert = { ...member, id: "group:unauthorized_plate:2026-09-23:TEST123",
    grouped: true, representative_id: memberId, local_date: "2026-09-23", member_hash: "reviewed-members" };
  const others = Array.from({ length: alertCount - 1 }, (_, index) => ({
    ...member, id: `other-${index}`, type: "outside_schedule",
    message: `Other alert ${index}`, registration_number: `OTHER${index}`,
  }));
  let resolved = false;
  const detailReads: string[] = [];
  await page.route("**/api/v1/alerts**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    let body: unknown;
    const open = resolved ? others : [groupAlert, ...others];
    const closed = resolved ? [{ ...member, status: "resolved", resolved_at: now }] : [];
    if (request.method() === "GET" && path === "/api/v1/alerts") body = open;
    else if (request.method() === "GET" && path === "/api/v1/alerts/history") {
      const status = new URL(request.url()).searchParams.get("status");
      body = history(status === "resolved" ? closed : status === "all" ? [...closed, ...open] : open);
    }
    else if (request.method() === "GET" && path === `/api/v1/alerts/${memberId}`) {
      detailReads.push(path);
      body = resolved ? { ...member, status: "resolved", resolved_at: now } : groupAlert;
    } else if (request.method() === "POST" && path === "/api/v1/alerts/groups/confirmation") {
      expect(request.postDataJSON()).toMatchObject({ group_id: groupAlert.id, count: 1, member_hash: groupAlert.member_hash });
      body = { confirmation_token: "reviewed-group", count: 1 };
    } else if (request.method() === "PATCH" && path === "/api/v1/alerts/action") {
      const action = request.postDataJSON();
      expect(action).toMatchObject(resolved
        ? { action: "reopen", alert_ids: [memberId] }
        : { action: "resolve", group_id: groupAlert.id, confirmation_token: "reviewed-group" });
      resolved = action.action === "resolve";
      body = { updated: 1, alert_ids: [memberId] };
    } else { await route.fallback(); return; }
    await route.fulfill({ json: body });
  });
  await page.goto("/");
  await page.getByRole("button", { name: /Unauthorised Plate, Access Denied/ }).click();
  await expect(page).toHaveURL(new RegExp(`/alerts\\?alert=${memberId}$`));
  await page.getByRole("button", { name: "Resolve", exact: true }).first().click();
  await page.getByRole("button", { name: "Resolve Alert", exact: true }).click();
  await expect(page.locator(".alert-review-row")).toHaveCount(alertCount - 1);
  await expect(page.getByRole("button", { name: "Reopen", exact: true })).toHaveCount(0);
  await expect(page.getByText("Showing the selected alert from outside this page.")).toHaveCount(0);
  await expect(page.locator(".error-banner")).toHaveCount(0);
  expect(detailReads).toContain(`/api/v1/alerts/${memberId}`);
  expect(unexpected).toEqual([]);
  await page.screenshot({ path: testInfo.outputPath("resolved-alert-after.png"), fullPage: false, animations: "disabled" });
  await page.getByRole("tab", { name: "Resolved", exact: true }).click();
  await expect(page.getByRole("button", { name: "Reopen", exact: true })).toBeVisible();
  await page.getByRole("tab", { name: "All", exact: true }).click();
  await expect(page.locator(".alert-review-row")).toHaveCount(alertCount);
  await expect(page.getByRole("button", { name: "Reopen", exact: true })).toBeVisible();
  await page.getByRole("tab", { name: "Resolved", exact: true }).click();
  await page.getByRole("button", { name: "Reopen", exact: true }).click();
  await expect(page.locator(".alert-review-row")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Resolve", exact: true })).toHaveCount(0);
  await page.getByRole("tab", { name: "Open", exact: true }).click();
  await expect(page.getByRole("button", { name: "Resolve", exact: true })).toHaveCount(alertCount);
  expect(unexpected).toEqual([]);
});
}

test("opens all route families with isolated loaded fixtures across viewport sizes", async ({ page }, testInfo) => {
  test.setTimeout(300_000);
  const unexpected = await installFixtures(page);
  const routes = ["/", "/activity", "/events", "/movements", "/alerts", "/people", "/groups", "/vehicles", "/schedules", "/passes", "/reports", "/logs", "/settings", "/settings/general", "/settings/gates", "/settings/garage-doors", "/settings/command-history", "/settings/missed-exit-recovery", "/settings/auth-security", "/integrations", "/settings/automations", "/settings/notifications", "/settings/lpr-tuning", "/settings/zones", "/settings/users"];
  const viewports = [{ name: "desktop", width: 1440, height: 1000 }, { name: "tablet", width: 900, height: 1000 }, { name: "mobile", width: 390, height: 844 }, { name: "mobile-short", width: 390, height: 600 }];
  for (const viewport of viewports) {
    await page.setViewportSize({ width: viewport.width, height: viewport.height });
    for (const path of routes) {
      await page.goto(path);
      await expect(page.locator("main")).not.toContainText("This view could not be loaded.");
      await expect(page.locator("main .loading-panel, main .loading-state")).toHaveCount(0, { timeout: 4000 });
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
      expect(overflow, `${viewport.name} ${path} horizontal overflow`).toBeLessThanOrEqual(1);
      const clippedPills = await page.locator("main .badge, main .vehicle-chip, main .schedule-dependency-pill, main .visitor-pass-status-pill").evaluateAll((elements) => elements.flatMap((element) => {
        const bounds = element.getBoundingClientRect();
        if (!bounds.width || !bounds.height || getComputedStyle(element).visibility === "hidden") return [];
        const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
        let node: Node | null;
        while ((node = walker.nextNode())) {
          if (!node.textContent?.trim()) continue;
          const range = document.createRange();
          range.selectNodeContents(node);
          for (const text of range.getClientRects()) {
            if (text.left < bounds.left - 1 || text.right > bounds.right + 1 || text.top < bounds.top - 1 || text.bottom > bounds.bottom + 1) {
              return [element.textContent?.trim()];
            }
          }
        }
        return [];
      }));
      expect(clippedPills, `${viewport.name} ${path} pill text must fit its container`).toEqual([]);
      if (viewport.name === "desktop" || viewport.name === "mobile") {
        const routeName = path === "/" ? "dashboard" : path.replace(/^\//, "").replaceAll("/", "-");
        await page.screenshot({ path: testInfo.outputPath(`${viewport.name}-${routeName}-after.png`), fullPage: false, animations: "disabled" });
      }
    }
  }
  expect(unexpected).toEqual([]);
});

test("keeps Settings state, search filters, role gates, and mobile dismissal in sync", async ({ page }) => {
  const unexpected = await installFixtures(page);
  await page.goto("/settings/general");
  await expect(page.getByRole("button", { name: "Collapse Settings" })).toBeVisible();
  await page.getByRole("button", { name: "Dashboard", exact: true }).click();
  await expect(page.getByRole("button", { name: "Expand Settings" })).toBeVisible();
  await page.goBack();
  await expect(page.getByRole("button", { name: "Collapse Settings" })).toBeVisible();
  await page.getByRole("button", { name: "Search anything" }).click();
  await page.getByRole("dialog", { name: "Global search" }).getByRole("combobox").fill("Ada");
  await page.getByRole("option", { name: /Ada Resident/ }).first().click();
  await page.getByRole("dialog", { name: "Global search" }).getByRole("button", { name: "Open" }).click();
  await expect(page.getByRole("textbox", { name: "Page filter" })).toHaveValue("Ada");
  await page.getByRole("button", { name: "Clear" }).click();
  await expect(page.getByRole("textbox", { name: "Page filter" })).toHaveCount(0);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByRole("button", { name: /navigation sidebar/i }).click();
  await page.getByRole("button", { name: "Dashboard", exact: true }).click();
  await expect(page.locator(".app-shell")).not.toHaveClass(/mobile-nav-open/);
  expect(unexpected).toEqual([]);
});

test("scrolls a lower active Settings destination into the sidebar viewport", async ({ page }) => {
  const unexpected = await installFixtures(page);
  await page.setViewportSize({ width: 1440, height: 600 });
  await page.goto("/settings/users");
  await expect(page.getByRole("button", { name: "Users" })).toBeInViewport();
  expect(unexpected).toEqual([]);
});

test("shows a complete touch navigation drawer at iPhone landscape size", async ({ browser, baseURL }, testInfo) => {
  const context = await browser.newContext({ baseURL, viewport: { width: 956, height: 440 }, hasTouch: true, isMobile: true });
  const page = await context.newPage();
  try {
    const unexpected = await installFixtures(page);
    await page.goto("/settings/users");
    await page.evaluate(() => {
      const root = document.documentElement;
      root.style.setProperty("--safe-top", "12px");
      root.style.setProperty("--safe-bottom", "12px");
      root.style.setProperty("--safe-left", "62px");
      root.style.setProperty("--safe-right", "38px");
    });
    const toggle = page.getByRole("button", { name: "Expand navigation sidebar" });
    await expect(toggle).toBeInViewport();
    await toggle.click();
    const sidebar = page.getByRole("dialog", { name: "Site navigation" });
    await expect(sidebar).toBeVisible();
    await expect.poll(async () => Math.round((await sidebar.boundingBox())?.x ?? -1)).toBe(0);
    const active = sidebar.getByRole("button", { name: "Users" });
    await expect(active).toBeInViewport();
    await expect(sidebar.getByRole("button", { name: "Close navigation" })).toBeInViewport();
    await expect(sidebar.getByRole("button", { name: "Account menu for Alex Operator" })).toBeInViewport();
    const navigationList = sidebar.getByRole("navigation", { name: "Main navigation" });
    expect(await navigationList.evaluate((node) => node.scrollHeight > node.clientHeight)).toBe(true);
    const bounds = await Promise.all([sidebar.boundingBox(), active.locator("svg").boundingBox(), active.locator("span").boundingBox()]);
    expect(bounds.every(Boolean)).toBe(true);
    const [rail, icon, label] = bounds as Array<{ x: number; y: number; width: number; height: number }>;
    for (const item of [icon, label]) {
      expect(item.x).toBeGreaterThanOrEqual(rail.x);
      expect(item.x + item.width).toBeLessThanOrEqual(rail.x + rail.width);
    }
    await page.screenshot({ path: testInfo.outputPath("iphone-landscape-settings-drawer-956x440-after.png"), fullPage: false });
    await navigationList.evaluate((node) => { node.scrollTop = 0; });
    await expect(sidebar.getByText("Operations", { exact: true })).toBeInViewport();
    await active.scrollIntoViewIfNeeded();
    await expect(active).toBeInViewport();
    await page.keyboard.press("Escape");
    await expect(sidebar).toHaveCount(0);
    await expect(toggle).toBeFocused();
    await page.setViewportSize({ width: 390, height: 844 });
    await page.evaluate(() => {
      document.documentElement.style.setProperty("--safe-left", "0px");
      document.documentElement.style.setProperty("--safe-right", "0px");
    });
    await toggle.click();
    await expect(sidebar).toBeVisible();
    await expect(active).toBeInViewport();
    await page.setViewportSize({ width: 956, height: 440 });
    await page.evaluate(() => {
      document.documentElement.style.setProperty("--safe-left", "62px");
      document.documentElement.style.setProperty("--safe-right", "38px");
    });
    await expect(active).toBeInViewport();
    await expect(sidebar.getByRole("button", { name: "Account menu for Alex Operator" })).toBeInViewport();
    await sidebar.getByRole("button", { name: "Close navigation" }).click();
    await expect(sidebar).toHaveCount(0);
    expect(unexpected).toEqual([]);
  } finally {
    await context.close();
  }
});

test("keeps long directory labels and missing avatars usable with enlarged text", async ({ page }) => {
  const unexpected = await installFixtures(page);
  const longName = "Residents with extended access for multiple homes and shared deliveries";
  await page.route("**/api/v1/groups", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([{ ...group, name: longName }]) }));
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/groups");
  await page.evaluate(() => { document.documentElement.style.fontSize = "22px"; document.body.style.fontSize = "1.15em"; });
  await expect(page.getByText(longName)).toBeVisible();
  await page.getByRole("button", { name: "Expand navigation sidebar" }).click();
  await expect(page.getByRole("button", { name: "Account menu for Alex Operator" })).toContainText("AO");
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect(overflow).toBeLessThanOrEqual(1);
  expect(unexpected).toEqual([]);
});

test("preserves a dirty group draft and keeps actions visible on a short phone", async ({ page }, testInfo) => {
  const unexpected = await installFixtures(page);
  await page.setViewportSize({ width: 390, height: 600 });
  await page.goto("/groups");
  await page.getByRole("button", { name: "Add Group" }).click();
  const editor = page.getByRole("dialog", { name: "Group" });
  await editor.getByLabel("Group name").fill("Draft group");
  await expect(editor.getByRole("button", { name: "Cancel" })).toBeInViewport();
  await expect(editor.getByRole("button", { name: "Save Group" })).toBeInViewport();
  await page.screenshot({ path: testInfo.outputPath("group-editor-mobile-short-after.png"), fullPage: false });
  await editor.getByRole("button", { name: "Cancel" }).click();
  const discard = page.getByRole("alertdialog", { name: "Discard unsaved group changes?" });
  await expect(discard.getByRole("button", { name: "Keep editing" })).toBeFocused();
  await expect(discard.getByRole("button", { name: "Discard" })).toBeInViewport();
  await page.screenshot({ path: testInfo.outputPath("group-discard-confirm-mobile-short.png"), fullPage: false, animations: "disabled" });
  await discard.getByRole("button", { name: "Keep editing" }).click();
  await expect(discard).toHaveCount(0);
  await expect(editor.getByLabel("Group name")).toHaveValue("Draft group");
  await page.keyboard.press("Escape");
  await expect(discard).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(discard).toHaveCount(0);
  await expect(editor.getByLabel("Group name")).toHaveValue("Draft group");
  await page.keyboard.press("Escape");
  await discard.getByRole("button", { name: "Discard" }).click();
  await expect(editor).toHaveCount(0);
  expect(unexpected).toEqual([]);
});

test("keeps Schedule actions reachable on a short phone", async ({ page }, testInfo) => {
  const unexpected = await installFixtures(page);
  await page.setViewportSize({ width: 390, height: 600 });
  await page.goto("/schedules");
  await page.getByRole("button", { name: "New Schedule" }).click();
  const editor = page.getByRole("dialog", { name: "Schedule" });
  await editor.getByLabel("Schedule name").fill("Early deliveries");
  await expect(editor.getByRole("button", { name: "Cancel" })).toBeInViewport();
  await expect(editor.getByRole("button", { name: "Create Schedule" })).toBeInViewport();
  await page.screenshot({ path: testInfo.outputPath("schedule-editor-mobile-short-after.png"), fullPage: false });
  await editor.getByRole("button", { name: "Cancel" }).click();
  await page.getByRole("alertdialog", { name: "Discard unsaved schedule changes?" }).getByRole("button", { name: "Discard" }).click();
  await expect(editor).toHaveCount(0);
  expect(unexpected).toEqual([]);
});

test("pages schedule assignments while keeping a changed schedule name", async ({ page }) => {
  const unexpected = await installFixtures(page);
  await page.goto("/schedules");
  await page.getByRole("button", { name: "Edit", exact: true }).click();
  const editor = page.getByRole("dialog", { name: "Schedule" });
  await expect(editor.getByText(person.display_name, { exact: true })).toBeVisible();
  const name = editor.getByLabel("Schedule name");
  await name.fill("Changed hours");
  const pages = editor.getByRole("navigation", { name: "Schedule assignment pages" });
  await pages.getByRole("button", { name: "Next" }).click();
  await expect(editor.getByText(vehicle.registration_number, { exact: true })).toBeVisible();
  await pages.getByRole("button", { name: "Previous" }).click();
  await expect(editor.getByText(person.display_name, { exact: true })).toBeVisible();
  await expect(name).toHaveValue("Changed hours");
  expect(unexpected).toEqual([]);
});

test("keeps Notification Save, Test, Cancel and preview reachable on mobile", async ({ page }, testInfo) => {
  const unexpected = await installFixtures(page);
  await page.setViewportSize({ width: 390, height: 600 });
  await page.goto("/settings/notifications");
  await page.getByRole("button", { name: "Add Notification" }).click();
  const editor = page.getByRole("dialog", { name: "Add Notification" });
  for (const name of ["Save", "Send Test", "Cancel"]) await expect(editor.getByRole("button", { name, exact: true })).toBeInViewport();
  await expect(editor.getByLabel("Live notification preview")).toBeHidden();
  await page.screenshot({ path: testInfo.outputPath("notification-editor-mobile-short-after.png"), fullPage: false });
  await editor.getByRole("button", { name: "Preview" }).click();
  await expect(editor.getByLabel("Live notification preview")).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("notification-preview-mobile-short-after.png"), fullPage: false });
  await editor.getByRole("button", { name: "Preview" }).click();
  await expect(editor.getByRole("button", { name: "Save", exact: true })).toBeInViewport();
  await editor.getByRole("button", { name: "Cancel" }).click();
  expect(unexpected).toEqual([]);
});

test("saves only the selected provider and explicitly clears it without touching an empty connection", async ({ page }) => {
  const unexpected = await installFixtures(page);
  const device = { id: "side_gate", key: "side_gate", name: "Side gate", kind: "gate", sort_order: 1, enabled: true, open_for_access: true, schedule_id: null };
  const confirmations: string[] = [];
  const writes: string[] = [];
  let selected = "";
  const saved = () => ({ ...device, bindings: selected ? [{ provider: "home_assistant", external_id: selected, enabled: true, config: {} }] : [] });
  await page.route("**/api/v1/access-devices?*", route => route.fulfill({ json: [saved()] }));
  await page.route("**/api/v1/action-confirmations", async route => {
    confirmations.push(route.request().postDataJSON().action);
    await route.fulfill({ json: { confirmation_token: "fixture-token" } });
  });
  await page.route("**/api/v1/access-devices/side_gate", async route => {
    expect(route.request().method()).toBe("PATCH");
    await route.fulfill({ json: saved() });
  });
  await page.route("**/api/v1/access-devices/side_gate/bindings/home_assistant", async route => {
    const data = route.request().postDataJSON();
    expect(route.request().method()).toBe("PUT");
    expect(data.confirmation_token).toBe("fixture-token");
    selected = data.external_id;
    writes.push(selected);
    await route.fulfill({ json: saved() });
  });
  await page.goto("/settings/gates");
  const field = page.getByLabel(/Home Assistant cover/);
  for (const value of ["cover.side_gate", ""]) {
    await field.fill(value);
    const refresh = page.waitForResponse(response => response.url().includes("/api/v1/access-devices?"));
    await page.getByRole("button", { name: "Save Device" }).click();
    await refresh;
    await expect(page.getByText("Device saved.", { exact: true })).toBeVisible();
    await expect(field).toHaveValue(value);
  }
  expect(writes).toEqual(["cover.side_gate", ""]);
  expect(confirmations).toEqual(["access_device.update", "access_device.binding.update", "access_device.update", "access_device.binding.update"]);
  expect(unexpected).toEqual([]);
});

test("does not send hidden General edits when saving Auth settings", async ({ page }) => {
  const unexpected = await installFixtures(page);
  const submitted: Record<string, unknown>[] = [];
  const general = [{ key: "app_name", category: "general", value: "IACS", is_secret: false, description: null }];
  const auth = [
    { key: "auth_cookie_name", category: "auth", value: "iacs_session", is_secret: false, description: null },
    { key: "auth_access_token_minutes", category: "auth", value: 30, is_secret: false, description: null },
    { key: "auth_remember_days", category: "auth", value: 14, is_secret: false, description: null },
    { key: "auth_cookie_secure", category: "auth", value: true, is_secret: false, description: null },
  ];
  await page.route("**/api/v1/settings?*", async (route) => {
    const category = new URL(route.request().url()).searchParams.get("category");
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(category === "general" ? general : auth) });
  });
  await page.route("**/api/v1/action-confirmations", async (route) => {
    submitted.push(route.request().postDataJSON() as Record<string, unknown>);
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ confirmation_id: "test-intent", confirmation_token: "test-token", action: "settings.update", expires_at: now }) });
  });
  await page.route("**/api/v1/settings", async (route) => {
    expect(route.request().method()).toBe("PATCH");
    submitted.push(route.request().postDataJSON() as Record<string, unknown>);
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ saved: true, settings: auth, changed_keys: ["auth_cookie_name"], activation: { state: "not_required", services: {} } }) });
  });
  await page.goto("/settings/general");
  await page.getByLabel("App name").fill("Unsaved name");
  const authLink = page.getByRole("button", { name: "Auth & Security" }).first();
  await authLink.click();
  const discard = page.getByRole("alertdialog", { name: "Discard unsaved settings changes?" });
  await discard.getByRole("button", { name: "Keep editing" }).click();
  await expect(page.getByLabel("App name")).toHaveValue("Unsaved name");
  await authLink.click();
  await discard.getByRole("button", { name: "Discard", exact: true }).click();
  await expect(page.getByLabel("Cookie name")).toHaveValue("iacs_session");
  await page.getByLabel("Cookie name").fill("new_session");
  await page.getByRole("button", { name: "Save Settings" }).click();
  await expect(page.getByText("Settings saved.")).toBeVisible();
  expect(JSON.stringify(submitted)).not.toContain("app_name");
  expect(JSON.stringify(submitted)).toContain("auth_cookie_name");
  expect(unexpected).toEqual([]);
});

test("blocks dependent editors after an initial read failure and recovers on retry", async ({ page }) => {
  const unexpected = await installFixtures(page);
  let unavailable = true;
  await page.route("**/api/v1/schedules", async (route) => {
    if (unavailable) await route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ detail: "Synthetic dependency outage" }) });
    else await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([schedule]) });
  });
  await page.goto("/schedules");
  const failure = page.getByRole("alert").filter({ hasText: "Schedules unavailable" });
  await expect(failure).toBeVisible();
  await expect(page.getByRole("button", { name: "New Schedule" })).toBeDisabled();
  unavailable = false;
  await failure.getByRole("button", { name: "Try again" }).click();
  await expect(page.getByRole("button", { name: "New Schedule" })).toBeVisible();
  await expect(page.getByText("Weekday access").first()).toBeVisible();
  expect(unexpected).toEqual([]);
});

test("keeps a dirty editor open during a pending save and sends one mutation", async ({ page }) => {
  const unexpected = await installFixtures(page);
  let releaseConfirmation: (() => void) | undefined;
  let confirmations = 0;
  let mutations = 0;
  await page.route("**/api/v1/action-confirmations", async (route) => {
    confirmations += 1;
    await new Promise<void>((resolve) => { releaseConfirmation = resolve; });
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ confirmation_id: "test-intent", confirmation_token: "test-token", action: "group.create", expires_at: now }) });
  });
  await page.route("**/api/v1/groups", async (route) => {
    if (route.request().method() === "GET") await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([group]) });
    else { mutations += 1; await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ ...group, name: "Pending draft" }) }); }
  });
  await page.goto("/groups");
  await page.getByRole("button", { name: "Add Group" }).click();
  const editor = page.getByRole("dialog", { name: "Group" });
  await editor.getByLabel("Group name").fill("Pending draft");
  await editor.getByRole("button", { name: "Save Group" }).click();
  await expect.poll(() => confirmations).toBe(1);
  await editor.dispatchEvent("submit");
  await page.keyboard.press("Escape");
  await expect(editor.getByRole("button", { name: "Cancel" })).toBeDisabled();
  await page.locator(".modal-backdrop").dispatchEvent("mousedown");
  await expect(editor).toBeVisible();
  expect(confirmations).toBe(1);
  releaseConfirmation?.();
  await expect(editor).toHaveCount(0);
  expect(mutations).toBe(1);
  expect(unexpected).toEqual([]);
});

test("clears search and account state across logout and another login", async ({ page }) => {
  const unexpected = await installFixtures(page);
  await page.route("**/api/v1/auth/logout", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ status: "logged_out" }) }));
  await page.route("**/api/v1/auth/login", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(account("standard")) }));
  await page.goto("/people");
  await page.getByRole("button", { name: "Search anything" }).click();
  await page.getByRole("dialog", { name: "Global search" }).getByRole("combobox").fill("Ada");
  await page.getByRole("option", { name: /Ada Resident/ }).first().click();
  await page.getByRole("dialog", { name: "Global search" }).getByRole("button", { name: "Open" }).click();
  await expect(page.getByRole("textbox", { name: "Page filter" })).toHaveValue("Ada");
  await page.getByRole("button", { name: "Account menu for Alex Operator" }).click();
  await page.getByRole("menuitem", { name: "Logout" }).click();
  await expect(page.getByRole("heading", { name: "Welcome back" })).toBeVisible();
  await page.getByLabel("Username").fill("standard");
  await page.getByLabel("Password").fill("synthetic-only");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("button", { name: "Dashboard", exact: true })).toBeVisible();
  await expect(page.getByRole("textbox", { name: "Page filter" })).toHaveCount(0);
  expect(unexpected).toEqual([]);
});

test("retains older investigation activity across updates and retries failed evidence on request", async ({ page }) => {
  let announceUpdate: (() => void) | undefined;
  const unexpected = await installFixtures(page, "admin", socket => {
    announceUpdate = () => socket.send(JSON.stringify({ type: "audit.log.created", payload: { log: { action: "access.denied" } }, created_at: now }));
    socket.onMessage(raw => {
      const message = JSON.parse(String(raw));
      if (message.type === "client.ping") socket.send(JSON.stringify({ type: "connection.pong", payload: { id: message.payload.id }, created_at: now }));
    });
  });
  const blocked = { episode_id: "trace-fixture-denied", kind: "trace", occurred_at: now, title: "Entry outside schedule", summary: "The weekday schedule withheld access.", outcome: "blocked" };
  const older = { ...blocked, episode_id: "trace-fixture-older", occurred_at: "2026-09-23T10:00:00Z", title: "Earlier authorized departure", outcome: "succeeded" };
  const latest = { ...blocked, episode_id: "trace-fixture-new", title: "Newly recorded entry" };
  const cursors: (string | null)[] = [];
  let detailRequests = 0, hasUpdate = false;
  await page.route("**/api/v1/telemetry/investigation-overview", route => route.fulfill({ json: {
    site_timezone: "Europe/London", resolved_range: {}, recent_problems: [blocked], incomplete_runs: [], repeated_problems: [], important_activity: [],
  } }));
  await page.route("**/api/v1/telemetry/activity?**", route => {
    const cursor = new URL(route.request().url()).searchParams.get("cursor");
    cursors.push(cursor);
    return route.fulfill({ json: { site_timezone: "Europe/London", resolved_range: {}, items: cursor ? [older] : hasUpdate ? [latest] : [blocked], next_cursor: cursor || hasUpdate ? null : "older-page" } });
  });
  await page.route("**/api/v1/telemetry/activity/trace-fixture-denied", route => {
    detailRequests++;
    if (detailRequests === 1) return route.fulfill({ status: 503, json: { detail: "Evidence temporarily unavailable" } });
    return route.fulfill({ json: {
      episode: blocked, site_timezone: "Europe/London", citations: [], configuration_context: [], raw: {},
      timeline: [{ id: "schedule-check", timestamp: now, title: "Schedule checked at observation time", description: "The stored schedule excluded this time." }],
    } });
  });
  await page.goto("/logs");
  const timeline = page.getByRole("region", { name: "Recorded activity" });
  await expect(timeline.getByText(blocked.title, { exact: true })).toBeVisible();
  await page.getByRole("region", { name: "Problems and blocked actions" }).getByRole("button", { name: /Entry outside schedule/ }).click();
  const retry = timeline.getByRole("button", { name: "Retry evidence" });
  await expect(retry).toBeVisible();
  await timeline.getByRole("button", { name: "Load older activity" }).click();
  await expect(timeline.getByText(older.title, { exact: true })).toBeVisible();
  expect(detailRequests).toBe(1);
  await retry.click();
  await expect(timeline.getByText("Schedule checked at observation time")).toBeVisible();
  expect(detailRequests).toBe(2);
  await expect.poll(() => Boolean(announceUpdate)).toBe(true);
  hasUpdate = true;
  announceUpdate!();
  const showLatest = page.getByRole("button", { name: "Show latest activity" });
  await expect(showLatest).toBeVisible({ timeout: 10_000 });
  await expect(timeline.getByText(older.title, { exact: true })).toBeVisible();
  expect(cursors).toEqual([null, "older-page"]);
  await showLatest.click();
  await expect(timeline.getByText(latest.title, { exact: true })).toBeVisible();
  await expect(timeline.getByText(older.title, { exact: true })).toHaveCount(0);
  expect(cursors).toEqual([null, "older-page", null]);
  expect(unexpected).toEqual([]);
});

test("Activity keeps movement evidence, filters and history on desktop and mobile", async ({ page }, testInfo) => {
  const unexpected = await installFixtures(page);
  const seen: string[] = [];
  page.on("request", request => seen.push(new URL(request.url()).pathname));
  await page.goto("/movements");
  await expect(page.getByRole("button", { name: "All movements" })).toHaveAttribute("aria-pressed", "true");
  await page.getByLabel("Search activity").fill("AB12");
  await expect.poll(() => seen.filter(path => path.endsWith("movements/history")).length).toBeGreaterThan(1);
  const row = page.locator(".activity-row").first();
  await row.focus();
  await row.press("Enter");
  const detail = page.getByRole("dialog", { name: "Ada Resident arrived" });
  await expect(detail.getByText("Phone location confirmed the return.")).toBeVisible();
  expect(seen.filter(path => path.endsWith("movements/movement-1"))).toHaveLength(1);
  await detail.getByText("Technical evidence").click();
  await expect(detail.getByText(/Synthetic recorded observation/)).toBeVisible();
  await expect(detail.getByText("Open receipt")).toHaveAttribute("href", "/settings/command-history?kind=cover&command=garage-123");
  await expect(detail.getByText("Open audit record")).toHaveAttribute("href", "/logs?episode=audit:audit-123");
  for (const [width, height] of [[1440, 960], [840, 800], [390, 600], [740, 340]]) {
    await page.setViewportSize({ width, height });
    await detail.getByText("Flag for review").scrollIntoViewIfNeeded();
    await expect(detail.getByText("Flag for review")).toBeInViewport();
    await expect(detail.getByRole("button", { name: "Close activity details" })).toBeInViewport({ ratio: 1 });
    await expect(detail.getByRole("heading", { name: "Ada Resident arrived" })).toBeInViewport();
    const body = detail.getByRole("region", { name: "Activity details" });
    expect(await body.evaluate(node => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1);
    expect(await detail.evaluate(node => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1);
    await page.screenshot({ animations: "disabled", path: testInfo.outputPath(`activity-admin-${width}.png`) });
  }
  await page.keyboard.press("Escape");
  await expect(detail).toHaveCount(0);
  await expect(page.getByLabel("Search activity")).toHaveValue("AB12");
  await expect(row).toBeFocused();
  expect(unexpected).toEqual([]);
});

test("Activity opens a family visit from Dashboard and keeps camera reads on demand", async ({ page }, testInfo) => {
  const unexpected = await installFixtures(page, "standard");
  let images = 0;
  await page.route("**/api/v1/events/event-1/snapshot", route => {
    images++;
    return route.fulfill({ contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="100"><rect width="200" height="100" fill="#746e56"/></svg>' });
  });
  await page.goto("/");
  await page.locator(".event-feed-row").first().click();
  await expect(page).toHaveURL(/activity\?event=event-1/);
  const detail = page.getByRole("dialog", { name: "Ada Resident arrived" });
  await expect(detail.getByText(/Main gate was confirmed/)).toBeVisible();
  await expect(detail.getByText(/prevented by its schedule/)).toBeVisible();
  await expect(detail.getByText("The return was confirmed.")).toBeVisible();
  await expect(detail).not.toContainText(/Phone|Technical evidence|review|receipt/);
  await expect(page.getByText(/Recovery attempts|All movements|Suppressed|Unresolved/)).toHaveCount(0);
  expect(images).toBe(0);
  for (const [width, height] of [[1440, 950], [768, 1024], [390, 600]]) {
    await page.setViewportSize({ width, height });
    expect(await detail.evaluate(node => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1);
    await page.screenshot({ animations: "disabled", path: testInfo.outputPath(`activity-family-${width}.png`) });
  }
  await detail.getByText("View snapshot").click();
  await expect(detail.getByRole("img", { name: /Snapshot for/ })).toBeVisible();
  expect(images).toBe(1);
  await page.goBack();
  await expect(page.locator(".event-feed-row").first()).toBeVisible();
  await page.goto("/events");
  await page.getByRole("combobox", { name: "Activity view" }).selectOption("departures");
  await page.locator(".activity-row").first().click();
  await expect(detail).toBeVisible();
  await page.goBack();
  await expect(detail).toHaveCount(0);
  await expect(page.getByRole("combobox", { name: "Activity view" })).toHaveValue("departures");
  expect(unexpected).toEqual([]);
});

test("Settings hub adapts across screens and themes using the console theme control", async ({ page }, testInfo) => {
  const unexpected = await installFixtures(page);
  await page.emulateMedia({ colorScheme: "dark" });
  await page.goto("/settings");
  const hub = page.getByRole("region", { name: "Settings pages" });
  await expect(hub.getByRole("button")).toHaveCount(12);
  await expect(page.getByRole("heading", { name: "Appearance" })).toHaveCount(0);
  await expect(page.getByRole("radio")).toHaveCount(0);
  const themeControl = page.getByRole("button", { name: "Theme", exact: true });

  for (const [width, height, columns] of [[1440, 1000, 3], [1024, 900, 2], [390, 844, 1]]) {
    await page.setViewportSize({ width, height });
    let lightSurface = "";
    let darkSurface = "";
    for (const mode of ["Light", "Dark", "System"]) {
      await themeControl.press("Enter");
      await expect(page.locator("html")).toHaveAttribute("data-theme", mode.toLowerCase());
      await expect.poll(() => hub.evaluate((node) => getComputedStyle(node).gridTemplateColumns.split(" ").length)).toBe(columns);
      expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
      const surface = await page.locator(".settings-home-group").first().evaluate((node) => getComputedStyle(node).backgroundColor);
      if (mode === "Light") lightSurface = surface;
      if (mode === "Dark") { darkSurface = surface; expect(darkSurface).not.toBe(lightSurface); }
      if (mode === "System") await expect(page.locator(".settings-home-group").first()).toHaveCSS("background-color", darkSurface);
      await page.evaluate(() => window.scrollTo(0, 0));
      await page.screenshot({ path: testInfo.outputPath(`settings-hub-${width}-${mode.toLowerCase()}.png`), fullPage: true, animations: "disabled" });
    }
    await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
    const destinationBottom = await hub.getByRole("button").evaluateAll((nodes) => Math.max(...nodes.map((node) => node.getBoundingClientRect().bottom)));
    expect(destinationBottom).toBeGreaterThan(0);
  }

  await themeControl.press("Enter");
  await themeControl.press("Enter");
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  expect(unexpected).toEqual([]);
});

test("Settings hub searches titles, descriptions and groups and navigates to a destination", async ({ page }) => {
  const unexpected = await installFixtures(page);
  await page.goto("/settings");
  const hub = page.getByRole("region", { name: "Settings pages" });
  const search = page.getByRole("searchbox", { name: "Find a setting" });
  await search.fill("  gAtEs  ");
  await expect(hub.getByRole("button", { name: "Gates", exact: true })).toBeVisible();
  await expect(hub.getByRole("button")).toHaveCount(1);
  await expect(page.locator(".settings-home-count")).toHaveText("1 result");
  await search.fill("fine-tune");
  await expect(hub.getByRole("button", { name: "LPR Tuning" })).toBeVisible();
  await search.fill("Access & Detection");
  await expect(hub.getByRole("button")).toHaveCount(5);
  await expect(hub.getByRole("heading", { name: "Administration" })).toHaveCount(0);
  await page.getByRole("button", { name: "Clear search" }).click();
  await expect(search).toBeFocused();
  await expect(hub.getByRole("button")).toHaveCount(12);
  await search.fill("no matching destination");
  await expect(page.getByRole("heading", { name: "No settings found" })).toBeVisible();
  await expect(page.locator(".settings-home-count")).toHaveText("0 results");
  await page.getByRole("button", { name: "Show all settings" }).click();
  await expect(search).toHaveValue("");
  await expect(search).toBeFocused();
  await hub.getByRole("button", { name: "General", exact: true }).click();
  await expect(page).toHaveURL(/\/settings\/general$/);
  expect(unexpected).toEqual([]);
});

test("Settings hub filters restricted destinations before searching and counting", async ({ page }) => {
  const unexpected = await installFixtures(page, "standard");
  await page.goto("/settings");
  const hub = page.getByRole("region", { name: "Settings pages" });
  await expect(hub.getByRole("button")).toHaveCount(6);
  await expect(page.locator(".settings-home-count")).toHaveText("6 settings");
  await expect(hub.getByRole("heading", { name: "Automation & Connectivity" })).toHaveCount(0);
  await page.getByRole("searchbox", { name: "Find a setting" }).fill("Missed Exit Recovery");
  await expect(page.locator(".settings-home-count")).toHaveText("0 results");
  await expect(hub.getByRole("button", { name: "Missed Exit Recovery" })).toHaveCount(0);
  expect(unexpected).toEqual([]);
});

test("explains restricted direct URLs without admin reads", async ({ page }) => {
  const unexpected = await installFixtures(page, "standard");
  await page.goto("/settings/automations");
  await expect(page.getByRole("heading", { name: "Administrator access required" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Automations" })).toHaveCount(0);
  await page.goto("/settings/users");
  await expect(page.getByRole("heading", { name: "Administrator access required" })).toBeVisible();
  await page.goto("/settings/command-history");
  await expect(page.getByRole("heading", { name: "Administrator access required" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Command History" })).toHaveCount(0);
  expect(unexpected).toEqual([]);
});

test("creates manual duration passes with a normalized plate and optional phone across screen sizes", async ({ page }, testInfo) => {
  const unexpected = await installFixtures(page);
  const confirmations: Record<string, unknown>[] = [];
  const created: Record<string, unknown>[] = [];
  let savedPass: Record<string, unknown> = pass;
  await page.route("**/api/v1/action-confirmations", async (route) => {
    confirmations.push(route.request().postDataJSON());
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ confirmation_token: "fixture-only-confirmation" }) });
  });
  await page.route("**/api/v1/visitor-passes", async (route) => {
    if (route.request().method() === "GET") { await route.fulfill({ json: [savedPass] }); return; }
    if (route.request().method() !== "POST") { await route.fallback(); return; }
    const payload = route.request().postDataJSON();
    created.push(payload);
    savedPass = { ...pass, ...payload };
    delete savedPass.confirmation_token;
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(savedPass) });
  });
  await page.route(`**/api/v1/visitor-passes/${pass.id}`, async (route) => {
    expect(route.request().method()).toBe("GET");
    await route.fulfill({ json: savedPass });
  });
  await page.goto("/passes");
  for (const [width, height] of [[1440, 900], [390, 600]]) {
    await page.setViewportSize({ width, height });
    await page.getByRole("button", { name: "Visitor Pass", exact: true }).click();
    const editor = page.getByRole("dialog", { name: "Visitor pass", exact: true });
    await expect(editor.getByRole("button", { name: "Specific vehicle" })).toHaveAttribute("aria-pressed", "true");
    await editor.getByRole("button", { name: "Time-only visitor" }).click();
    await editor.getByLabel("Visitor name").fill("Fixture time visitor");
    await page.screenshot({ path: testInfo.outputPath(`time-pass-${width}x${height}.png`), animations: "disabled" });
    await editor.getByRole("button", { name: "Create Pass", exact: true }).click();
    await page.getByRole("alertdialog").getByRole("button", { name: "Allow time-only access" }).click();
    await expect(editor).toHaveCount(0);
    expect(created.at(-1)).toMatchObject({ pass_type: "one-time", number_plate: null });
    await page.getByRole("button", { name: "Visitor Pass", exact: true }).click();
    await editor.getByRole("button", { name: "Duration", exact: true }).click();
    await expect(editor.getByRole("textbox", { name: "Number plate", exact: true })).toHaveJSProperty("required", true);
    await expect(editor.getByRole("textbox", { name: "Visitor phone", exact: true })).toHaveJSProperty("required", false);
    await editor.getByRole("textbox", { name: "Visitor name", exact: true }).fill("Fixture Duration Visitor");
    await editor.getByRole("textbox", { name: "Number plate", exact: true }).fill("ab 12-cde");
    await page.screenshot({ path: testInfo.outputPath(`duration-pass-${width}x${height}.png`), animations: "disabled" });
    await editor.getByRole("button", { name: "Create Pass", exact: true }).click();
    await expect(editor).toHaveCount(0);
    expect(created.at(-1)).toMatchObject({ pass_type: "duration", number_plate: "AB12CDE", visitor_phone: null, confirmation_token: "fixture-only-confirmation" });
    expect(confirmations.at(-1)).toMatchObject({ action: "visitor_pass.create", payload: { number_plate: "AB12CDE", visitor_phone: null } });
  }
  const selectedRead = page.waitForResponse((response) => new URL(response.url()).pathname === `/api/v1/visitor-passes/${pass.id}` && response.request().method() === "GET");
  await page.locator(".visitor-pass-card").first().click();
  expect(await (await selectedRead).json()).toMatchObject({ id: pass.id, status: pass.status,
    pass_type: "duration", visitor_name: "Fixture Duration Visitor", number_plate: "AB12CDE" });
  const tabs = page.getByRole("tablist", { name: "Visitor Pass details", exact: true });
  await expect(tabs.getByRole("tab")).toHaveText(["Details", "Log"]);
  expect(unexpected).toEqual([]);
});

test("keeps a complete report preview and export reachable across themes and screens", async ({ page }, testInfo) => {
  const unexpected = await installFixtures(page, "standard");
  await page.route("**/api/v1/reports/person-movements/preview", async (route) => {
    expect(route.request().method()).toBe("POST");
    const request = route.request().postDataJSON();
    expect(request.person_id).toBe(person.id);
    const report = reportPreviewContract.ready.report;
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
      ...reportPreviewContract.ready,
      report: { ...report, generated_at: now, generated_label: "23 Sep 2026 at 11:30",
        subject: { type: "person", id: person.id, label: person.display_name },
        person: { ...report.person, id: person.id, display_name: person.display_name, vehicles: [vehicle] },
        period: { ...report.period, start: request.period_start, end: request.period_end,
          label: "16 Sep at 11:30 to 23 Sep at 11:30", start_label: "16 Sep 2026", end_label: "23 Sep 2026", duration_label: "7 days" },
        summary: { arrivals: 1, departures: 0, total: 1, first_event: "23 Sep at 11:30" },
        events: [{ ...event, id: "preview-event", occurred_label: "23 Sep at 11:30", type_label: "Arrival", tone: "green", detail: "Access granted", source_label: "Gate LPR", confidence_percent: 98, duration: { label: "New Arrival", tone: "new" } }] }
    }) });
  });
  await page.goto("/reports");
  await page.getByRole("combobox", { name: "Subject" }).focus();
  await page.getByRole("option", { name: /Ada Resident/ }).click();
  await expect(page.getByLabel("Report preview")).toBeVisible();
  for (const theme of ["light", "dark"]) {
    await page.evaluate((value) => { document.documentElement.dataset.theme = value; }, theme);
    for (const [width, height] of [[1440, 900], [768, 1024], [390, 844], [844, 390]]) {
      await page.setViewportSize({ width, height });
      await expect(page.getByRole("combobox", { name: "Subject" })).toHaveValue(person.display_name);
      const exportButton = page.getByRole("button", { name: "Export PDF" });
      await expect(exportButton).toBeEnabled();
      await exportButton.scrollIntoViewIfNeeded();
      await expect(exportButton).toBeVisible();
      await exportButton.focus();
      await expect(exportButton).toBeFocused();
      const overflow = await page.evaluate(() => ({ width: document.documentElement.clientWidth, scroll: document.documentElement.scrollWidth }));
      expect(overflow.scroll).toBeLessThanOrEqual(overflow.width + 1);
      await page.getByLabel("Report preview").scrollIntoViewIfNeeded();
      await page.screenshot({ path: testInfo.outputPath(`reports-ready-${theme}-${width}x${height}.png`), fullPage: true, animations: "disabled" });
    }
  }
  expect(unexpected).toEqual([]);
});

test("browses a thousand-person directory in bounded pages on desktop and mobile", async ({ page }, testInfo) => {
  const unexpected = await installFixtures(page, "standard");
  const people = Array.from({ length: 1000 }, (_, index) => ({ ...person,
    id: `paged-person-${index + 1}`, first_name: "Resident", last_name: String(index + 1).padStart(4, "0"),
    display_name: `Resident ${String(index + 1).padStart(4, "0")}`, vehicles: []
  }));
  const reads: number[] = [];
  await page.route("**/api/v1/people?*", async (route) => {
    expect(route.request().method()).toBe("GET");
    const params = new URL(route.request().url()).searchParams;
    const limit = Number(params.get("limit") ?? 50);
    expect(limit).toBeLessThanOrEqual(50);
    const offset = Number(params.get("cursor") ?? 0);
    reads.push(offset);
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
      items: people.slice(offset, offset + limit), total: people.length,
      next_cursor: offset + limit < people.length ? String(offset + limit) : null
    }) });
  });
  await page.goto("/people");
  const firstPerson = page.getByRole("button", { name: /Resident 0001/ });
  const nextPerson = page.getByRole("button", { name: /Resident 0051/ });
  for (const [width, height] of [[1440, 900], [390, 844]]) {
    await page.setViewportSize({ width, height });
    await expect(firstPerson).toBeVisible();
    await expect(page.getByLabel("Previous directory page")).toBeDisabled();
    await page.getByLabel("Next directory page").click();
    await expect(nextPerson).toBeVisible();
    await expect(firstPerson).toHaveCount(0);
    await expect(page.getByLabel("Previous directory page")).toBeEnabled();
    await expect(page.getByText("1000 results", { exact: true })).toBeVisible();
    const overflow = await page.evaluate(() => ({ width: document.documentElement.clientWidth, scroll: document.documentElement.scrollWidth }));
    expect(overflow.scroll).toBeLessThanOrEqual(overflow.width + 1);
    await page.screenshot({ path: testInfo.outputPath(`directory-page-two-${width}x${height}.png`), animations: "disabled" });
    await page.getByLabel("Previous directory page").click();
    await expect(firstPerson).toBeVisible();
  }
  expect(reads).toContain(50);
  expect(unexpected).toEqual([]);
});

test("retains unsupported notification content through trigger change and allows explicit replacement", async ({ page }, testInfo) => {
  const unexpected = await installFixtures(page);
  await page.setViewportSize({ width: 390, height: 600 });
  const historical = {id: "retained", type: "retired.channel", custom: {ordered: [2, 1]}, media: null};
  await page.route("**/api/v1/notifications/rules", (route) => route.fulfill({json: [{
    id: "retained-rule", name: "Retained notification", trigger_event: "authorized_entry",
    is_active: false, conditions: [], actions: [historical],
  }]}));
  await page.route("**/api/v1/notifications/catalog", (route) => route.fulfill({json: {
    triggers: [{id: "arrivals", label: "Arrivals", events: [
      {value: "authorized_entry", label: "Authorized Entry", severity: "info", description: "Fixture arrival"},
      {value: "gate_malfunction", label: "Gate Malfunction", severity: "warning", description: "Fixture malfunction"},
    ]}],
    variables: [], integrations: [{id: "in_app", name: "Dashboard", provider: "Dashboard", configured: true,
      endpoints: [{id: "dashboard", provider: "Dashboard", label: "All signed-in dashboards", detail: "Fixture"}]}],
    actionable_notifications: [], gate_malfunction_stages: [], mock_context: {},
  }}));
  await page.goto("/settings/notifications");
  await page.getByRole("button", {name: "Retained notification", exact: true}).click();
  const editor = page.getByRole("dialog", {name: "Edit Notification", exact: true});
  await expect(editor.getByRole("alert")).toContainText("unsupported");
  await editor.getByRole("button", {name: "Preview", exact: true}).click();
  await expect(editor.getByLabel("Live notification preview")).toContainText("This retained action is unsupported.");
  await editor.getByRole("button", {name: "Preview", exact: true}).click();
  await editor.getByRole("button", {name: /Authorized Entry/}).click();
  await page.getByRole("button", {name: /Gate Malfunction/}).click();
  await expect(editor.getByRole("alert")).toContainText("unsupported");
  await expect(editor.getByText("retired.channel", {exact: true}).first()).toBeVisible();
  await editor.getByRole("button", {name: "Remove action", exact: true}).click();
  await expect(editor.getByRole("alert")).toHaveCount(0);
  await editor.getByRole("button", {name: "Add Action", exact: true}).click();
  await page.getByRole("button", {name: "In-App Notification", exact: false}).click();
  await page.getByRole("button", {name: /Dashboard/}).last().click();
  await page.getByRole("button", {name: "Confirm Selection", exact: true}).click();
  await expect(editor.locator(".workflow-action-card")).toContainText("In-App Notification");
  await page.screenshot({path: testInfo.outputPath("workflow-retained-replaced.png"), fullPage: true});
  expect(unexpected).toEqual([]);
});

test("shows partial voice delivery truth and retired integration absence using inert receipts", async ({ page }, testInfo) => {
  const unexpected = await installFixtures(page);
  let reads = 0;
  await page.route("**/api/v1/notifications/runs?*", async (route) => {
    reads += 1;
    expect(route.request().method()).toBe("GET");
    await route.fulfill({ json: [{ id: "synthetic-voice-run", queued_at: now, review_state: "open", status: "review_required", trigger_event: "vehicle.known_plate", review_reason: "provider_outcome_unknown", actions: [{ index: 0, accepted_any: true, partial_failure: true, review_required: true, destination_outcomes: [
      { target: "media_player.first", delivery: "accepted" }, { target: "media_player.second", delivery: "unknown" }, { target: "media_player.third", delivery: "not_sent" },
    ] }] }] });
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/settings/notifications");
  expect(reads).toBe(0);
  await page.getByText("Notification delivery history", { exact: true }).click();
  const history = page.getByRole("region", { name: "Notification deliveries" });
  await expect(history.getByText("media_player.first: Accepted", { exact: true })).toBeVisible();
  await expect(history.getByText("media_player.second: Unknown", { exact: true })).toBeVisible();
  await expect(history.getByText("media_player.third: Not Sent", { exact: true })).toBeVisible();
  await expect(history.getByText(/Provider acceptance does not prove audible playback/)).toBeVisible();
  await expect(history.getByRole("button", { name: /send|retry|replay/i })).toHaveCount(0);
  await page.screenshot({ path: testInfo.outputPath("voice-partial-receipts-phone.png"), fullPage: true });
  await page.goto("/integrations");
  await expect(page.getByRole("button", { name: /^Home Assistant/ })).toBeVisible();
  await expect(page.getByRole("button", { name: /iCloud Calendar/ })).toHaveCount(0);
  expect(unexpected).toEqual([]);
});

test("shows the resident’s approval device, expiry and GPS cutoff across screen sizes", async ({ page }, testInfo) => {
  const unexpected = await installFixtures(page);
  const attempt: RecoveryAttempt = {
    duration_ms: 4300, saga_id: null, command_id: null,
    id: "attempt-1", occurred_at: now, owner_id: person.id, owner_name: person.display_name,
    vehicle_id: vehicle.id, registration_number: vehicle.registration_number, event_id: "event-1",
    outcome: "expired", method: "none", reason: "resident_approval_expired", policy_version: 1,
    checks: { last_away_age_s: 405, last_away_limit_s: 300 }, timeline: [],
    notification: { approval_recipient: person.display_name, approval_device: "notify.mobile_app_resident",
      approval_action_state: "expired", approval_provider_accepted_at: now }
  };
  let receiptReads = 0;
  await page.route("**/api/v1/missed-exit-recovery/attempts/attempt-1", route => {
    receiptReads++;
    return route.fulfill({ json: receiptReads === 1 ? {
      ...attempt, outcome: "awaiting_resident", reason: "resident_approval_pending", next_expiry_in_ms: 250,
      notification: { ...attempt.notification, approval_action_state: "pending" },
    } : attempt });
  });
  const trackerReads: string[] = [];
  page.on("request", request => {
    const url = new URL(request.url());
    if (url.pathname.endsWith("/recovery-trackers")) trackerReads.push(url.searchParams.get("owner_id") ?? "");
  });
  await page.goto("/settings/missed-exit-recovery?attempt=attempt-1");
  const detail = page.getByRole("region", { name: "Recovery attempt details" });
  await expect(detail.getByText("resident_approval_expired")).toBeVisible();
  expect(receiptReads).toBe(2);
  for (const [width, height] of [[1366, 900], [768, 1024], [390, 844], [844, 390]]) {
    await page.setViewportSize({ width, height });
    await expect(detail.getByText("notify.mobile_app_resident")).toBeVisible();
    await expect(detail.getByText("405", { exact: true })).toBeVisible();
    await expect(detail.getByText("300", { exact: true })).toBeVisible();
    await expect(page.getByLabel(/Notify when this resident/)).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(1);
    await detail.getByText("notify.mobile_app_resident").scrollIntoViewIfNeeded();
    await page.screenshot({ path: testInfo.outputPath(`recovery-${width}x${height}.png`), animations: "disabled" });
  }
  expect(trackerReads).toEqual([]);
  await page.goto("/settings/missed-exit-recovery");
  await expect(page.getByLabel(/Notify when this resident/)).toBeVisible();
  await page.getByRole("combobox", { name: "Configure owner" }).selectOption(person.id);
  await expect.poll(() => trackerReads).toEqual([person.id]);
  expect(unexpected).toEqual([]);
});

test("Activity keeps the older page, search and scroll when returning from a visit", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 390, height: 600 });
  await page.emulateMedia({ reducedMotion: "reduce", colorScheme: "dark" });
  const unexpected = await installFixtures(page, "standard");
  const older: string[] = [];
  await page.route("**/api/v1/events/history?**", route => {
    const params = new URL(route.request().url()).searchParams;
    const cursor = params.get("cursor");
    if (cursor) older.push(params.get("q") ?? "");
    const items = Array.from({ length: 50 }, (_, index) =>
      ({ ...event, id: index === 30 && cursor ? event.id : `fixture-${cursor ?? "new"}-${index}` }));
    return route.fulfill({ json: { ...history(items), next_cursor: cursor ? null : "earlier" } });
  });
  await page.goto("/activity");
  await page.getByLabel("Search activity").fill("AB12");
  await page.getByRole("button", { name: "Next page" }).click();
  await expect(page.getByText("Page 2", { exact: true })).toBeVisible();
  const row = page.locator(".activity-row").nth(30);
  await row.scrollIntoViewIfNeeded();
  const top = await row.evaluate(node => node.getBoundingClientRect().top);
  await row.click();
  const detail = page.getByRole("dialog", { name: "Ada Resident arrived" });
  await expect(detail).toHaveCount(1);
  await expect(detail.getByRole("button", { name: "Refresh details" })).toBeInViewport();
  await page.screenshot({ animations: "disabled", path: testInfo.outputPath("activity-family-dark.png") });
  await page.goBack();
  await expect(detail).toHaveCount(0);
  await expect(page.getByText("Page 2", { exact: true })).toBeVisible();
  await expect(page.getByLabel("Search activity")).toHaveValue("AB12");
  await expect.poll(async () => Math.abs(await row.evaluate(node => node.getBoundingClientRect().top) - top)).toBeLessThan(3);
  expect(older).toEqual(["AB12"]);
  expect(unexpected).toEqual([]);
});


for (const role of ["admin", "standard"] as const) {
  test(`reviews Needs attention from the dashboard as ${role}`, async ({ page }, testInfo) => {
    const unexpected = await installFixtures(page, role);
    if (role === "standard") await page.setViewportSize({ width: 390, height: 844 });
    const issue = {
      id: "incident-1", grouped: false, type: "operational",
      severity: "critical", status: "open", message: "The gate controller rejected the opening request.",
      event_id: event.id, registration_number: "SYN123", count: 1, local_date: null,
      created_at: now, first_seen_at: now, last_seen_at: now, resolved_at: null, snapshot_url: null,
    };
    let filtered = false;
    await page.route("**/api/v1/alerts**", async (route) => {
      const url = new URL(route.request().url());
      if (url.pathname === "/api/v1/alerts/history") {
        filtered = url.searchParams.get("type") === "operational";
        return route.fulfill({ json: history([issue]) });
      }
      if (url.pathname === "/api/v1/alerts") return route.fulfill({ json: [issue] });
      return route.fallback();
    });
    await page.goto("/");
    await expect(page.locator(".anomaly-feed-row").first()).toContainText("Needs attention");
    await page.getByRole("button", { name: "Review issues" }).click();
    await expect(page.getByLabel("Filter by alert type")).toHaveValue("operational");
    await expect(page.locator(".alert-review-row")).toContainText(issue.message);
    await expect(page.getByRole("button", { name: "Resolve", exact: true })).toHaveCount(role === "admin" ? 1 : 0);
    expect(filtered).toBeTruthy();
    await page.screenshot({ path: testInfo.outputPath(`attention-${role}.png`), animations: "disabled" });
    await expect(page.getByRole("link", { name: "View activity" })).toHaveAttribute("href", "/activity?event=event-1");
    expect(unexpected).toEqual([]);
  });
}

test("cancelled Back restores a dirty editor and search waits for discard", async ({ page }) => {
  const unexpected = await installFixtures(page);
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/people");
  await page.getByRole("navigation", { name: "Main navigation" }).getByRole("button", { name: "Groups", exact: true }).click();
  await page.getByRole("button", { name: "Add Group" }).click();
  const editor = page.getByRole("dialog", { name: "Group" });
  await editor.getByLabel("Group name").fill("Draft group");
  const discard = page.getByRole("alertdialog", { name: "Discard unsaved group changes?" });
  await page.goBack();
  await discard.getByRole("button", { name: "Keep editing" }).click();
  await expect(discard).toHaveCount(0);
  await expect(page).toHaveURL(/\/groups$/);
  await expect(editor.getByLabel("Group name")).toHaveValue("Draft group");
  await page.keyboard.press("Control+k");
  const search = page.getByRole("dialog", { name: "Global search" });
  await search.getByRole("combobox").fill("Ada");
  await expect(search.getByRole("option", { name: /Ada Resident/ })).toBeVisible();
  await search.getByRole("combobox").press("Control+Enter");
  await discard.getByRole("button", { name: "Keep editing" }).click();
  await expect(discard).toHaveCount(0);
  await expect(editor.getByLabel("Group name")).toHaveValue("Draft group");
  await expect(page).toHaveURL(/\/groups$/);
  await expect(page.getByLabel("Page filter")).toHaveCount(0);
  await page.goBack();
  await discard.getByRole("button", { name: "Discard", exact: true }).click();
  await expect(page).toHaveURL(/\/people$/);
  await expect(editor).toHaveCount(0);
  await page.goForward();
  await expect(page).toHaveURL(/\/groups$/);
  await expect(page.getByRole("button", { name: "Add Group" })).toBeVisible();
  expect(unexpected).toEqual([]);
});
