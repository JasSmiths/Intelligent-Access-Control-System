"""Rank projected search keys in PostgreSQL, then fetch only the selected previews."""
import re
import uuid
from collections import defaultdict
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel
from sqlalchemy import (
    DateTime,
    Select,
    SQLColumnExpression,
    String,
    case,
    cast,
    func,
    literal,
    or_,
    select,
    true,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, load_only, selectinload

from app.models import (
    AccessEvent,
    Anomaly,
    AutomationRule,
    Group,
    NotificationRule,
    Person,
    Schedule,
    User,
    Vehicle,
    VehiclePersonAssignment,
    VisitorPass,
)
from app.models.core import ALERT_SEARCH_TEXT, EVENT_SEARCH_TEXT
from app.models.enums import (
    AccessDecision,
    AccessDirection,
    AnomalySeverity,
    AnomalyType,
    TimingClassification,
)
from app.modules.lpr.base import normalize_registration_number
from app.services.access.plate_matching import normalized_vehicle_plate
from app.services.attention import ALERT_CONTEXT_PLATE, alert_message
from app.services.directory.representation import (
    assigned_people_for_vehicle,
    assigned_vehicles_for_person,
)

SearchResultType = Literal[
    "person", "vehicle", "group", "schedule", "visitor_pass", "access_event",
    "alert", "user", "automation_rule", "notification_rule",
]
ViewTarget = Literal[
    "people", "vehicles", "groups", "schedules", "passes", "activity", "alerts",
    "users", "settings_automations", "settings_notifications",
]


class SearchTarget(BaseModel):
    view: ViewTarget
    route_search: str | None = None


class SearchPreviewFact(BaseModel):
    label: str
    value: str


class SearchPreview(BaseModel):
    title: str
    body: str | None = None
    badges: list[str]
    facts: list[SearchPreviewFact]


class GlobalSearchResult(BaseModel):
    id: str
    type: SearchResultType
    label: str
    subtitle: str
    filter_value: str
    target: SearchTarget
    preview: SearchPreview


def _keys(
    kind: SearchResultType, priority: int, identity: SQLColumnExpression[uuid.UUID],
    label: SQLColumnExpression[str], *fields: SQLColumnExpression[Any],
    plate: SQLColumnExpression[Any] | None = None, plate_priority: int = 0,
    timestamp: SQLColumnExpression[datetime] | None = None,
) -> Select[Any]:
    # Field boundaries distinguish exact, prefix, word and substring matches.
    return select(
        literal(kind).label("kind"), identity.label("id"), func.lower(label).label("label"),
        func.lower(func.concat_ws("\n", "", label, *fields, "")).label("terms"),
        (plate if plate is not None else literal("", String)).label("plate"),
        literal(priority).label("priority"), literal(plate_priority).label("plate_priority"),
        (timestamp if timestamp is not None else literal(None, DateTime(timezone=True))).label("stamp"),
    )


def _history_keys(text: str, plate: str, limit: int) -> list[Select[Any]]:
    alert_plate = func.coalesce(ALERT_CONTEXT_PLATE, AccessEvent.registration_number)
    # Only compare the history enums when the query can actually match one.
    # Other searches can use the two trigram indexes, even in a generic plan.
    # Let "AB 12" find both source text and AB12. Only the exact predicate
    # below decides whether any of these candidates actually match.
    fragments = re.findall("[a-z0-9]+", text)
    pattern = "%" + "%".join(fragments) + "%"
    event_match = EVENT_SEARCH_TEXT.like(pattern) if fragments else EVENT_SEARCH_TEXT.contains(text, autoescape=True)
    alert_match = ALERT_SEARCH_TEXT.like(pattern) if fragments else ALERT_SEARCH_TEXT.contains(text, autoescape=True)
    plate_match = event_match
    for field, choices in ((AccessEvent.direction, AccessDirection), (AccessEvent.decision, AccessDecision),
                           (AccessEvent.timing_classification, TimingClassification)):
        if matches := [item for item in choices if text in item.value]:
            event_match = or_(event_match, field.in_(matches))
    for field, choices in ((Anomaly.anomaly_type, AnomalyType), (Anomaly.severity, AnomalySeverity)):
        if matches := [item for item in choices if text in item.value]:
            alert_match = or_(alert_match, field.in_(matches))
    if text in "open":
        alert_match = or_(alert_match, Anomaly.resolved_at.is_(None))
    if text in "resolved":
        alert_match = or_(alert_match, Anomaly.resolved_at.is_not(None))
    alerts = _keys("alert", 5, Anomaly.id, Anomaly.message, Anomaly.anomaly_type, Anomaly.severity,
                   case((Anomaly.resolved_at.is_(None), "open"), else_="resolved"),
                   plate=alert_plate, plate_priority=4, timestamp=Anomaly.created_at)
    sources = [
        _keys("access_event", 6, AccessEvent.id, AccessEvent.registration_number, AccessEvent.direction,
              AccessEvent.decision, AccessEvent.timing_classification, AccessEvent.source,
              plate=AccessEvent.registration_number, plate_priority=1, timestamp=AccessEvent.occurred_at).where(event_match),
        alerts.select_from(Anomaly).outerjoin(Anomaly.event).where(alert_match),
    ]
    if plate:
        # Older alerts may only have an event link. Every such row for this
        # event has the same plate score, so only its first page can win.
        linked = (select(Anomaly.id, Anomaly.message, Anomaly.created_at)
                  .where(Anomaly.event_id == AccessEvent.id, ALERT_CONTEXT_PLATE.is_(None))
                  .order_by(func.lower(Anomaly.message).collate("C"), Anomaly.created_at.desc(), Anomaly.id)
                  .limit(limit).lateral())
        sources.append(
            _keys("alert", 5, linked.c.id, linked.c.message, plate=AccessEvent.registration_number,
                  plate_priority=4, timestamp=linked.c.created_at)
            .select_from(AccessEvent).join(linked, true())
            .where(plate_match, AccessEvent.registration_number.contains(plate))
        )
    return sources


def _ranked_keys(query: str, *, admin: bool, limit: int) -> Select[Any]:
    links = select(VehiclePersonAssignment.vehicle_id, VehiclePersonAssignment.person_id).union(
        select(Vehicle.id, Vehicle.person_id).where(Vehicle.person_id.is_not(None))
    ).subquery()
    private = (Person.home_assistant_mobile_app_notify_service,
               cast(Person.home_assistant_presence_input_boolean_entity_ids, String)) if admin else ()
    text = " ".join(query.lower().split())
    plate = normalize_registration_number(query)
    sources = [
        _keys("person", 0, Person.id, Person.display_name, Person.first_name, Person.last_name,
              Group.name, Schedule.name, *private, plate=normalized_vehicle_plate(), plate_priority=2)
        .select_from(Person).outerjoin(Person.group).outerjoin(Person.schedule)
        .outerjoin(links, links.c.person_id == Person.id).outerjoin(Vehicle, Vehicle.id == links.c.vehicle_id),
        _keys("vehicle", 2, Vehicle.id, Vehicle.registration_number, Vehicle.make, Vehicle.model,
              Vehicle.color, Vehicle.description, Person.display_name, Schedule.name, plate=normalized_vehicle_plate())
        .select_from(Vehicle).outerjoin(Vehicle.schedule)
        .outerjoin(links, links.c.vehicle_id == Vehicle.id).outerjoin(Person, Person.id == links.c.person_id),
        _keys("group", 3, Group.id, Group.name, Group.subtype, Group.category, Group.description),
        _keys("schedule", 4, Schedule.id, Schedule.name, Schedule.description, Schedule.time_blocks),
        _keys("visitor_pass", 1, VisitorPass.id, VisitorPass.visitor_name, VisitorPass.visitor_phone,
              VisitorPass.status, VisitorPass.pass_type, VisitorPass.vehicle_colour, VisitorPass.vehicle_make,
              plate=VisitorPass.number_plate, plate_priority=2, timestamp=VisitorPass.expected_time),
        *_history_keys(text, plate, limit),
    ]
    if admin:
        sources.extend([
            _keys("user", 7, User.id, User.full_name, User.first_name, User.last_name, User.username,
                  User.email, User.mobile_phone_number, User.role),
            _keys("automation_rule", 8, AutomationRule.id, AutomationRule.name, AutomationRule.description,
                  AutomationRule.trigger_keys, AutomationRule.last_run_status),
            _keys("notification_rule", 9, NotificationRule.id, NotificationRule.name, NotificationRule.trigger_event),
        ])
    keys = union_all(*sources).subquery().c
    text_rank = case(
        (func.strpos(keys.terms, f"\n{text}\n") > 0, 0),
        (func.strpos(keys.terms, f"\n{text}") > 0, 10),
        (func.strpos(keys.terms, f" {text}") > 0, 20),
        else_=30,
    ) + keys.priority
    match = keys.terms.contains(text, autoescape=True)
    score = text_rank
    if plate:
        starts = keys.plate.startswith(plate)
        partial = keys.plate.contains(plate)
        score = case(
            (keys.plate == plate, keys.plate_priority),
            (starts, 10 + keys.plate_priority),
            (partial, 30 + keys.plate_priority),
            else_=text_rank,
        )
        match = or_(match, partial)
    # A shared vehicle can match via several owners. Only its best score competes.
    return (
        select(keys.kind, keys.id).where(match).group_by(keys.kind, keys.id, keys.label, keys.stamp)
        .order_by(func.min(score), keys.label.collate("C"), keys.kind, keys.stamp.desc().nulls_last(), keys.id)
        .limit(limit)
    )


def _title(value: str) -> str:
    return value.replace("_", " ").replace("-", " ").title()


def _status(active: bool) -> str:
    return "Active" if active else "Inactive"


def _dated(status: str | None, expiry: date | None) -> str:
    return " until ".join(part for part in [status, expiry.isoformat() if expiry else None] if part)


def _preview(
    kind: SearchResultType, identity: uuid.UUID, view: ViewTarget, label: str, subtitle: str,
    badges: list[str], facts: dict[str, str | datetime | None], *, body: str | None = None,
    route: str | None = None, filter_value: str | None = None,
) -> GlobalSearchResult:
    return GlobalSearchResult(
        id=str(identity), type=kind, label=label, subtitle=subtitle, filter_value=filter_value or label,
        target=SearchTarget(view=view, route_search=route),
        preview=SearchPreview(title=label, body=body, badges=badges, facts=[
            SearchPreviewFact(label=key, value=value.isoformat() if isinstance(value, datetime) else value)
            for key, value in facts.items() if value
        ]),
    )


async def _directory_previews(
    session: AsyncSession, selected: dict[str, list[uuid.UUID]], *, admin: bool,
) -> list[GlobalSearchResult]:
    results = []
    if ids := selected.get("person"):
        private = (Person.garage_door_entity_ids, Person.home_assistant_presence_input_boolean_entity_ids) if admin else ()
        people = await session.scalars(select(Person).where(Person.id.in_(ids)).options(
            load_only(Person.display_name, Person.notes, Person.is_active, *private),
            joinedload(Person.group).load_only(Group.name), joinedload(Person.schedule).load_only(Schedule.name),
            selectinload(Person.vehicles).load_only(Vehicle.registration_number),
            selectinload(Person.vehicle_assignments).joinedload(VehiclePersonAssignment.vehicle)
            .load_only(Vehicle.registration_number),
        ))
        for person in people:
            group = person.group.name if person.group else ""
            badges = ["Person", _status(person.is_active)]
            if group:
                badges.append(group)
            facts: dict[str, str | datetime | None] = {
                "Group": group, "Schedule": person.schedule.name if person.schedule else "",
                "Vehicles": ", ".join(v.registration_number for v in assigned_vehicles_for_person(person)),
            }
            if admin:
                facts["Garage doors"] = ", ".join(person.garage_door_entity_ids)
                facts["Presence input_booleans"] = ", ".join(person.home_assistant_presence_input_boolean_entity_ids)
            results.append(_preview("person", person.id, "people", person.display_name or "Unnamed person",
                                    "Directory person", badges, facts, body=person.notes or ""))
    if ids := selected.get("vehicle"):
        vehicles = await session.scalars(select(Vehicle).where(Vehicle.id.in_(ids)).options(
            load_only(Vehicle.registration_number, Vehicle.make, Vehicle.model, Vehicle.color, Vehicle.description,
                      Vehicle.is_active, Vehicle.mot_status, Vehicle.mot_expiry, Vehicle.tax_status, Vehicle.tax_expiry),
            joinedload(Vehicle.owner).load_only(Person.display_name),
            joinedload(Vehicle.schedule).load_only(Schedule.name),
            selectinload(Vehicle.person_assignments).joinedload(VehiclePersonAssignment.person).load_only(Person.display_name),
        ))
        for vehicle in vehicles:
            owners = ", ".join(p.display_name for p in assigned_people_for_vehicle(vehicle))
            detail = " ".join(part for part in (vehicle.color, vehicle.make, vehicle.model) if part)
            results.append(_preview("vehicle", vehicle.id, "vehicles", vehicle.registration_number,
                                    owners or detail or "Vehicle", ["Vehicle", _status(vehicle.is_active)], {
                "Owner": owners, "Vehicle": detail, "Schedule": vehicle.schedule.name if vehicle.schedule else "",
                "MOT": _dated(vehicle.mot_status, vehicle.mot_expiry), "Tax": _dated(vehicle.tax_status, vehicle.tax_expiry),
            }, body=vehicle.description))
    if ids := selected.get("group"):
        counts = select(func.count()).select_from(Person).where(Person.group_id == Group.id).scalar_subquery()
        for group, count in await session.execute(select(Group, counts).where(Group.id.in_(ids))):
            category = _title(group.category.value)
            results.append(_preview("group", group.id, "groups", group.name, f"{category} group", ["Group", category],
                                    {"Category": category, "Subtype": group.subtype, "People": str(count)},
                                    body=group.description))
    if ids := selected.get("schedule"):
        for schedule in await session.scalars(select(Schedule).where(Schedule.id.in_(ids))):
            days = ", ".join(day.title() for day, times in schedule.time_blocks.items() if times)
            results.append(_preview("schedule", schedule.id, "schedules", schedule.name, "Access schedule", ["Schedule"],
                                    {"Active days": days, "Updated": schedule.updated_at}, body=schedule.description))
    return results


async def _activity_previews(session: AsyncSession, selected: dict[str, list[uuid.UUID]]) -> list[GlobalSearchResult]:
    results = []
    if ids := selected.get("visitor_pass"):
        passes = await session.scalars(select(VisitorPass).where(VisitorPass.id.in_(ids)).options(load_only(
            VisitorPass.visitor_name, VisitorPass.number_plate, VisitorPass.visitor_phone, VisitorPass.status,
            VisitorPass.pass_type, VisitorPass.expected_time, VisitorPass.arrival_time, VisitorPass.departure_time,
            VisitorPass.vehicle_colour, VisitorPass.vehicle_make,
        )))
        for visit in passes:
            status = _title(visit.status.value)
            results.append(_preview("visitor_pass", visit.id, "passes", visit.visitor_name, visit.number_plate or status,
                                    ["Visitor Pass", status, _title(visit.pass_type.value)], {
                "Plate": visit.number_plate, "Phone": visit.visitor_phone, "Expected": visit.expected_time,
                "Arrived": visit.arrival_time, "Departed": visit.departure_time,
                "Vehicle": " ".join(part for part in (visit.vehicle_colour, visit.vehicle_make) if part),
            }, filter_value=visit.number_plate))
    if ids := selected.get("access_event"):
        visitor = AccessEvent.raw_payload["visitor_pass"]["visitor_name"]
        events = await session.execute(select(
            AccessEvent, case((func.jsonb_typeof(visitor) == "string", visitor.astext)),
        ).where(AccessEvent.id.in_(ids)).options(load_only(
            AccessEvent.registration_number, AccessEvent.decision, AccessEvent.direction, AccessEvent.source,
            AccessEvent.occurred_at,
        )))
        for event, name in events:
            decision, direction = _title(event.decision.value), _title(event.direction.value)
            results.append(_preview("access_event", event.id, "activity", event.registration_number,
                                    f"{direction} {decision}", ["Access Event", decision], {
                "Decision": decision, "Direction": direction, "Source": event.source, "Occurred": event.occurred_at,
                "Visitor": name,
            }, route=f"?event={event.id}"))
    if ids := selected.get("alert"):
        alerts = await session.execute(select(
            Anomaly, ALERT_CONTEXT_PLATE, AccessEvent.registration_number,
        ).outerjoin(Anomaly.event).where(Anomaly.id.in_(ids)).options(load_only(
            Anomaly.anomaly_type, Anomaly.severity, Anomaly.message, Anomaly.resolved_at, Anomaly.created_at,
        )))
        for alert, plate, linked_plate in alerts:
            registration = plate or linked_plate
            status = "Resolved" if alert.resolved_at else "Open"
            severity = _title(alert.severity.value)
            message = alert_message(alert)
            results.append(_preview("alert", alert.id, "alerts", registration or _title(alert.anomaly_type.value),
                                    message, ["Alert", severity, status], {
                "Message": message, "Plate": registration, "Severity": severity, "Status": status, "Created": alert.created_at,
            }, body=message, route=f"?alert={alert.id}", filter_value=registration or message))
    return results


async def _admin_previews(session: AsyncSession, selected: dict[str, list[uuid.UUID]]) -> list[GlobalSearchResult]:
    results = []
    if ids := selected.get("user"):
        users = await session.scalars(select(User).where(User.id.in_(ids)).options(load_only(
            User.full_name, User.first_name, User.last_name, User.username, User.email, User.mobile_phone_number,
            User.last_login_at, User.role, User.is_active,
        )))
        for user in users:
            display = user.full_name or f"{user.first_name} {user.last_name}".strip() or user.username
            results.append(_preview("user", user.id, "users", display, f"@{user.username}",
                                    ["User", _title(user.role.value), _status(user.is_active)], {
                "Username": user.username, "Email": user.email, "Mobile": user.mobile_phone_number,
                "Last login": user.last_login_at,
            }))
    if ids := selected.get("automation_rule"):
        automations = await session.scalars(select(AutomationRule).where(AutomationRule.id.in_(ids)).options(load_only(
            AutomationRule.name, AutomationRule.description, AutomationRule.is_active, AutomationRule.trigger_keys,
            AutomationRule.last_run_status, AutomationRule.next_run_at,
        )))
        for rule in automations:
            active = _status(rule.is_active)
            results.append(_preview("automation_rule", rule.id, "settings_automations", rule.name,
                                    "Automation rule", ["Automation", active], {
                "Status": active, "Triggers": ", ".join(rule.trigger_keys), "Last run": rule.last_run_status,
                "Next run": rule.next_run_at,
            }, body=rule.description))
    if ids := selected.get("notification_rule"):
        notifications = await session.scalars(select(NotificationRule).where(NotificationRule.id.in_(ids)).options(
            load_only(NotificationRule.name, NotificationRule.is_active, NotificationRule.trigger_event, NotificationRule.last_fired_at),
        ))
        for notification in notifications:
            active = _status(notification.is_active)
            results.append(_preview("notification_rule", notification.id, "settings_notifications", notification.name,
                                    "Notification rule", ["Notification", active], {
                "Status": active, "Trigger": notification.trigger_event, "Last fired": notification.last_fired_at,
            }))
    return results


async def search(session: AsyncSession, *, query: str, admin: bool, limit: int) -> list[GlobalSearchResult]:
    if not query.strip():
        return []
    keys = (await session.execute(_ranked_keys(query, admin=admin, limit=limit))).all()
    selected: dict[str, list[uuid.UUID]] = defaultdict(list)
    for kind, identity in keys:
        selected[kind].append(identity)
    results = await _directory_previews(session, selected, admin=admin)
    results.extend(await _activity_previews(session, selected))
    if admin:
        results.extend(await _admin_previews(session, selected))
    previews = {(item.type, item.id): item for item in results}
    # Concurrent deletion can remove a winner between ranking and presentation.
    return [item for kind, identity in keys if (item := previews.get((kind, str(identity)))) is not None]
