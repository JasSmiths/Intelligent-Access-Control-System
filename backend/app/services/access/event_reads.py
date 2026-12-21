"""One scalar snapshot for the public access resource and its movement journal.

Neither raw movement summaries nor realtime delivery are journal authority. The
bounded two-row probe exposes conflicting legacy links without selecting a winner.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime
from enum import Enum, StrEnum
from typing import Any, NotRequired

from sqlalchemy import (
    ColumnElement,
    String,
    bindparam,
    case,
    func,
    literal,
    literal_column,
    or_,
    select,
    true,
)
from sqlalchemy.orm import aliased, defer, selectinload
from sqlalchemy.sql import Select
from typing_extensions import TypedDict

from app.models import AccessDeviceCommandRecord, AccessEvent, Anomaly, MovementSagaRecord, Person
from app.models.core import EVENT_VISITOR_IS_TEXT, EVENT_VISITOR_NAME
from app.models.enums import AccessDecision, AccessDirection, MovementSagaState
from app.services.access.plate_matching import history_match
from app.services.snapshots import access_event_snapshot_url
from app.services.vehicle_information_contracts import vehicle_model_name


class VisitOutcome(StrEnum):
    DENIED = "denied"
    PENDING = "pending"
    CONFIRMED = "confirmed"
    FAILED = "failed"
    DEPARTURE = "departure"
    SUPPRESSED = "suppressed"
    HISTORICAL = "historical"
    EXTERNAL = "external"
    UNKNOWN = "unknown"


def visit_outcome(journal: type[MovementSagaRecord], conflict: ColumnElement[bool]) -> ColumnElement[str]:
    """A finished journal is not proof of admission. Review flags are independent."""
    raw = AccessEvent.raw_payload
    decision = func.coalesce(AccessEvent.decision, journal.decision)
    direction = func.coalesce(AccessEvent.direction, journal.direction)
    return case(
        (decision == AccessDecision.DENIED, VisitOutcome.DENIED.value),
        (or_(conflict, AccessEvent.decision != journal.decision, AccessEvent.direction != journal.direction),
         VisitOutcome.UNKNOWN.value),
        (journal.state == MovementSagaState.SUPPRESSED, VisitOutcome.SUPPRESSED.value),
        (raw["external_admission"]["mode"].astext.in_(("arrival", "departure")), VisitOutcome.EXTERNAL.value),
        (or_(journal.admission_status == "historical", raw["backfill"]["hardware_actions_suppressed"].astext == "true"),
         VisitOutcome.HISTORICAL.value),
        ((direction == AccessDirection.EXIT) & (decision == AccessDecision.GRANTED), VisitOutcome.DEPARTURE.value),
        ((AccessEvent.direction == AccessDirection.ENTRY) & (AccessEvent.decision == AccessDecision.GRANTED)
         & (journal.admission_status == "verified") & (func.jsonb_typeof(journal.admission_evidence) == "object")
         & (journal.admission_evidence != {}), VisitOutcome.CONFIRMED.value),
        (or_(journal.admission_status == "denied", journal.state == MovementSagaState.FAILED), VisitOutcome.FAILED.value),
        (or_(journal.admission_status == "pending", journal.state.in_((
            MovementSagaState.OBSERVED, MovementSagaState.DIRECTION_RESOLVED,
            MovementSagaState.PHYSICAL_COMMAND_PENDING, MovementSagaState.PHYSICAL_COMMAND_ACCEPTED,
        ))), VisitOutcome.PENDING.value),
        else_=VisitOutcome.UNKNOWN.value,
    )


class PublicAccessEvent(TypedDict):
    id: str
    resource_revision: int
    registration_number: str
    direction: str
    decision: str
    confidence: float
    source: str
    occurred_at: str | None
    timing_classification: str
    outcome: VisitOutcome
    anomaly_count: int
    open_anomaly_count: int
    visitor_pass_id: str | None
    visitor_name: str | None
    visitor_pass_mode: str | None
    external_admission_mode: str | None
    external_admission_source: str | None
    snapshot_url: str | None
    snapshot_captured_at: str | None
    snapshot_bytes: int | None
    snapshot_width: int | None
    snapshot_height: int | None
    snapshot_camera: str | None
    movement_saga: dict[str, Any] | None


class HistoryVisit(PublicAccessEvent):
    person_name: str | None
    vehicle_description: NotRequired[str]


def _text_json(path: Any) -> Any:
    return case((func.jsonb_typeof(path) == "string", path.astext), else_=None)


def movement_query(*, detail: bool = False) -> Select[Any]:
    m = MovementSagaRecord
    other = aliased(m)
    conflict = select(other.id).where(
        other.access_event_id == m.access_event_id, other.id != m.id,
    ).correlate(m).exists()
    query = select(m, visit_outcome(m, conflict).label("outcome")).outerjoin(
        AccessEvent, AccessEvent.id == m.access_event_id,
    )
    if detail:
        return query.options(selectinload(m.gate_commands))
    return query.options(defer(m.intent_payload), defer(m.decision_payload),
                         defer(m.state_history), defer(m.admission_evidence))


def _event_queries() -> tuple[Select[Any], Select[Any]]:
    """Build the two immutable SQL projections once. Each read supplies its own filters and session."""
    m = MovementSagaRecord
    pair = (select(m.id, m.decision, m.direction, m.state, m.admission_status, m.admission_evidence,
                   m.reconciliation_required, m.gate_command_required, m.presence_committed, m.updated_at)
            .where(m.access_event_id == AccessEvent.id).order_by(m.id).limit(2)
            .correlate(AccessEvent).subquery())
    first = select(pair, func.count().over().label("links")).limit(1).lateral()
    journal = aliased(m, first)
    alerts = (select(
        func.count().label("anomaly_count"),
        func.count().filter(Anomaly.resolved_at.is_(None)).label("open_anomaly_count"),
    ).where(Anomaly.event_id == AccessEvent.id).correlate(AccessEvent).lateral())
    raw = AccessEvent.raw_payload
    query = select(
        AccessEvent.id,
        AccessEvent.resource_revision,
        AccessEvent.registration_number,
        AccessEvent.direction,
        AccessEvent.decision,
        AccessEvent.confidence,
        AccessEvent.source,
        AccessEvent.occurred_at,
        AccessEvent.timing_classification,
        AccessEvent.snapshot_path,
        AccessEvent.snapshot_bytes,
        AccessEvent.snapshot_width,
        AccessEvent.snapshot_height,
        AccessEvent.snapshot_captured_at,
        AccessEvent.snapshot_camera,
        alerts.c.anomaly_count, alerts.c.open_anomaly_count,
        visit_outcome(journal, first.c.links > 1).label("outcome"),
        first.c.links, journal.id.label("journal_id"), journal.state.label("journal_state"),
        journal.gate_command_required, journal.presence_committed, journal.reconciliation_required,
        journal.updated_at.label("journal_updated_at"),
        _text_json(raw["visitor_pass"]["id"]).label("visitor_pass_id"),
        case((EVENT_VISITOR_IS_TEXT, EVENT_VISITOR_NAME)).label("visitor_name"),
        _text_json(raw["visitor_pass"]["mode"]).label("visitor_pass_mode"),
        _text_json(raw["external_admission"]["mode"]).label("external_admission_mode"),
        _text_json(raw["external_admission"]["source"]).label("external_admission_source"),
    ).select_from(AccessEvent).outerjoin(first, true()).join(alerts, true())
    return query, query.add_columns(
        journal.admission_status, journal.admission_evidence["gate_command_id"].astext.label("gate_command_id"),
    )


EVENT_SUMMARY, EVENT_DETAIL = _event_queries()
EVENT_PERSON_NAME = (
    select(Person.display_name).where(Person.id == AccessEvent.person_id)
    .correlate(AccessEvent).scalar_subquery().label("person_name")
)


def public_event_page(
    ids: Select[tuple[uuid.UUID]], limit: int, *, search: str = "", projection: Select[Any] = EVENT_SUMMARY,
) -> Select[Any]:
    """Page the IDs before looking up movement and alert evidence, including for broad searches."""
    order = (AccessEvent.occurred_at.desc(), AccessEvent.id.desc())
    # Generic plans can scan the whole event table to join even a small page
    # when LIMIT is unknown. Expose the validated size at each paging step.
    page_size = literal(limit, literal_execute=True)
    if search:
        # Keep each lookup indexable. An event can match both the registered
        # person and the plate, so deduplicate before taking the final page.
        candidates = ids.add_columns(AccessEvent.occurred_at).order_by(*order).limit(page_size)
        events = candidates.where(or_(
            history_match(search, AccessEvent.registration_number, AccessEvent.source),
            EVENT_VISITOR_IS_TEXT & EVENT_VISITOR_NAME.icontains(search, autoescape=True),
        ))
        people = candidates.join(Person, Person.id == AccessEvent.person_id).where(
            Person.display_name.icontains(search, autoescape=True),
        )
        matches = events.union(people).subquery()
        page = (
            select(matches.c.id).order_by(matches.c.occurred_at.desc(), matches.c.id.desc())
            .limit(page_size).subquery()
        )
    else:
        page = ids.order_by(*order).limit(page_size).subquery()
    return projection.join(page, page.c.id == AccessEvent.id).order_by(*order)


def _unnamed_vehicle(event: type[AccessEvent]) -> ColumnElement[bool]:
    return (
        event.vehicle_id.is_(None) & event.person_id.is_(None)
        & event.raw_payload["visitor_pass"]["visitor_name"].astext.is_(None)
    )


def _vehicle_fields(event: type[AccessEvent]) -> dict[str, ColumnElement[str | None]]:
    info = event.raw_payload["vehicle_information"]
    return {
        key: func.nullif(func.btrim(_text_json(info[key])), "")
        for key in ("colour", "make", "model")
    }


def _history_query() -> Select[Any]:
    """Fill a missing label from an earlier exact plate match in the same site day."""
    earlier = aliased(AccessEvent)
    own = _vehicle_fields(AccessEvent)
    saved = _vehicle_fields(earlier)
    day_start = func.date_trunc("day", AccessEvent.occurred_at, bindparam("site_zone", type_=String))
    # A second sighting need not have qualified for an arrival lookup. Search
    # beyond the visible page, but never mix records or borrow a later result.
    previous = (
        select(*(value.label(key) for key, value in saved.items()))
        .where(
            _unnamed_vehicle(AccessEvent), func.coalesce(*own.values()).is_(None),
            earlier.registration_number == AccessEvent.registration_number,
            earlier.occurred_at >= day_start, earlier.occurred_at < AccessEvent.occurred_at,
            earlier.created_at <= bindparam("as_of"),
            earlier.raw_payload.has_key("vehicle_information"),
            _unnamed_vehicle(earlier), func.coalesce(*saved.values()).is_not(None),
        )
        .order_by(earlier.occurred_at.desc(), earlier.id.desc())
        .limit(1).correlate(AccessEvent).lateral()
    )
    fields = [
        case((AccessEvent.vehicle_id.is_(None), func.coalesce(value, previous.c[key]))).label(f"vehicle_{key}")
        for key, value in own.items()
    ]
    return EVENT_SUMMARY.outerjoin(previous, true()).add_columns(EVENT_PERSON_NAME, *fields)


HISTORY_SUMMARY = _history_query()


def _enum_text(value: object) -> str:
    return str(value.value) if isinstance(value, Enum) else str(value)


def _time_text(value: object) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str):
        return datetime.fromisoformat(value).isoformat()
    return None


def _optional_text(value: object) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def public_event_payload(row: Mapping[str, Any], *, admin: bool) -> PublicAccessEvent:
    movement = None
    if admin and row["links"] == 1:
        movement = {
            "id": str(row["journal_id"]),
            "state": _enum_text(row["journal_state"]),
            "reconciliation_required": row["reconciliation_required"],
            "gate_command_required": row["gate_command_required"],
            "presence_committed": row["presence_committed"],
            "failure_detail": None,
            "updated_at": _time_text(row["journal_updated_at"]),
        }
    elif admin and row["links"]:
        movement = {
            "id": None,
            "state": "held",
            "reconciliation_required": True,
            "gate_command_required": False,
            "presence_committed": False,
            "failure_detail": "Conflicting movement records require review.",
            "updated_at": None,
        }
    has_snapshot = bool(row["snapshot_path"])
    return {
        "id": str(row["id"]),
        "resource_revision": row["resource_revision"],
        "registration_number": row["registration_number"],
        "direction": _enum_text(row["direction"]),
        "decision": _enum_text(row["decision"]),
        "confidence": row["confidence"],
        "source": row["source"],
        "occurred_at": _time_text(row["occurred_at"]),
        "timing_classification": _enum_text(row["timing_classification"]),
        "outcome": VisitOutcome(row["outcome"]),
        "anomaly_count": row["anomaly_count"],
        "open_anomaly_count": row["open_anomaly_count"],
        "visitor_pass_id": _optional_text(row["visitor_pass_id"]),
        "visitor_name": _optional_text(row["visitor_name"]),
        "visitor_pass_mode": _optional_text(row["visitor_pass_mode"]),
        "external_admission_mode": _optional_text(row["external_admission_mode"]),
        "external_admission_source": _optional_text(row["external_admission_source"]),
        "snapshot_url": access_event_snapshot_url(row["id"]) if has_snapshot else None,
        "snapshot_captured_at": _time_text(row["snapshot_captured_at"]) if has_snapshot else None,
        "snapshot_bytes": row["snapshot_bytes"] if has_snapshot else None,
        "snapshot_width": row["snapshot_width"] if has_snapshot else None,
        "snapshot_height": row["snapshot_height"] if has_snapshot else None,
        "snapshot_camera": row["snapshot_camera"] if has_snapshot else None,
        "movement_saga": movement,
    }


def history_visit_payload(row: Mapping[str, Any], *, admin: bool) -> HistoryVisit:
    visit = HistoryVisit(**public_event_payload(row, admin=admin), person_name=row["person_name"])
    if visit["person_name"] or visit["visitor_name"]:
        return visit
    colour = (row["vehicle_colour"] or "").strip().title()
    make = (row["vehicle_make"] or "").strip()
    # Earlier visits can still have the full trim and powertrain in their model.
    model = vehicle_model_name(make, row["vehicle_model"])
    make = make.upper() if len(make) <= 3 else make.title()
    description = " ".join(part for part in (colour, make, model) if part)
    if description:
        visit["vehicle_description"] = description
    return visit


def automatic_garages(event_id: uuid.UUID) -> Select[Any]:
    """Exact origin only. Keep the JSON key literal for prepared index seeks."""
    command = AccessDeviceCommandRecord
    return (
        select(command.id, command.origin_context["target_label"].astext.label("label"),
               command.state, command.accepted, command.reason_code,
               command.provider_receipts[-1]["state"].astext.label("initial_state"))
        .where(command.origin_context.is_not(None),
               literal_column("(origin_context ->> 'access_event_id')") == str(event_id),
               command.origin_context["kind"].astext == "automatic_access_garage",
               command.action == "open", command.gate_command_id.is_(None))
        .order_by(command.created_at, command.id).limit(33)
    )
