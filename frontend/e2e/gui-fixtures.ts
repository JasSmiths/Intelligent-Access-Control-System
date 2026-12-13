import type { Page, WebSocketRoute } from "playwright/test";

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
      case "/api/v1/integrations/home-assistant/entities": body = { cover_entities: [], input_boolean_entities: [], media_player_entities: [], mobile_app_notification_services: [], mobile_app_notification_mappings: [] }; break;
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

export { account, event, group, history, installFixtures, now, pass, person, schedule, vehicle };
