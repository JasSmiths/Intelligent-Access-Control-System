"""Current recognition authority, shared by access and automation dispatch.

Only durable server observations can authorize a recognition-driven effect.
This owner reads current domain facts; it neither resolves new identity nor
reserves/consumes visitors, calls providers, or updates presence.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import Select, func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, joinedload

from app.models import (
    AccessEvent,
    LprIngestEvent,
    NotificationActionContext,
    Person,
    Schedule,
    ScheduleOverride,
    SystemSetting,
    Vehicle,
    VisitorPass,
)
from app.models.enums import AccessDecision, AccessDirection
from app.services.access.reads import VISITOR_PASS_PAYLOAD_KEY
from app.services.resident_location_contracts import PHONE_LOCATION_FOLLOWUP
from app.services.schedules import ScheduleEvaluation, evaluate_vehicle_schedule
from app.services.settings import RuntimeConfig, get_runtime_config_for_session
from app.services.visitor_passes import get_visitor_pass_service

RECOGNITION_MAX_AGE_SECONDS = 60


class RecognitionAuthorizationDenied(ValueError):
    """A new hardware attempt is not authorized; an existing receipt is retained."""


@dataclass(frozen=True)
class RecognitionDispatchCheckpoint:
    event_id: uuid.UUID
    checked_at: datetime
    expires_at: datetime
    vehicle_id: uuid.UUID | None
    person_id: uuid.UUID | None
    visitor_pass_id: uuid.UUID | None


def recognition_vehicle() -> Select[tuple[Vehicle]]:
    """One scalar-relationship read. Dispatch refreshes it only after taking locks."""
    owner = joinedload(Vehicle.owner)
    return select(Vehicle).options(
        defer(Vehicle.vehicle_photo_data_url, raiseload=True),
        owner.defer(Person.profile_photo_data_url, raiseload=True),
        owner.joinedload(Person.schedule),
        owner.joinedload(Person.group),
        joinedload(Vehicle.schedule),
    )


async def recognition_schedule(
    session: AsyncSession, vehicle: Vehicle, at: datetime, config: RuntimeConfig,
) -> ScheduleEvaluation:
    return await evaluate_vehicle_schedule(
        session, vehicle, at, timezone_name=config.site_timezone,
        default_policy=config.schedule_default_policy,
    )


async def observation_schedule(
    session: AsyncSession, vehicle: Vehicle | None, visitor: VisitorPass | None, mode: str | None,
    captured_at: datetime, config: RuntimeConfig,
) -> ScheduleEvaluation | None:
    """Evaluate the identity already selected for this live or retained observation."""
    if vehicle is not None:
        return await recognition_schedule(session, vehicle, captured_at, config)
    if visitor is not None:
        return ScheduleEvaluation(
            allowed=True, source=f"visitor_pass_{mode or 'match'}",
            reason=f"Visitor pass matched for {visitor.visitor_name}.",
        )
    return None


def recognition_deadline(captured_at: datetime, first_received_at: datetime) -> datetime:
    if captured_at.tzinfo is None or first_received_at.tzinfo is None:
        raise RecognitionAuthorizationDenied("Recognition timestamps must include a timezone.")
    return min(captured_at.astimezone(UTC), first_received_at.astimezone(UTC)) + timedelta(
        seconds=RECOGNITION_MAX_AGE_SECONDS
    )


async def recognition_origin_for_event(session: AsyncSession, event: AccessEvent) -> datetime:
    """Original durable receipt, including an authorized resident derivative."""
    received_at = await session.scalar(
        select(func.min(LprIngestEvent.received_at)).where(
            LprIngestEvent.access_event_id == event.id
        )
    )
    if received_at is None and event.source == "resident_missed_exit_recovery":
        # A resident-approved derivative retains its original LPR deadline.
        # Its scoped 120-second gate authority belongs only to resident_recovery;
        # ordinary automation/hardware never gains a fresh recognition window.
        origin = (event.raw_payload or {}).get("resident_recovery") or {}
        try:
            context = await session.get(NotificationActionContext, uuid.UUID(origin["context_id"]))
            original_id = uuid.UUID(origin["original_event_id"])
        except (ValueError, TypeError, KeyError) as exc:
            raise RecognitionAuthorizationDenied(
                "Resident recovery provenance is invalid."
            ) from exc
        if (
            context is None
            or context.action != "resident.missed_exit.allow_entry"
            or context.outcome != "authorized"
            or context.access_event_id != original_id
            or context.person_id != event.person_id
            or (context.metadata_ or {}).get("recovery_event_id") != str(event.id)
        ):
            raise RecognitionAuthorizationDenied("Resident recovery provenance is no longer valid.")
        original = await session.get(AccessEvent, original_id)
        if original is None or original.occurred_at != event.occurred_at:
            raise RecognitionAuthorizationDenied(
                "Resident recovery original observation is unavailable."
            )
        received_at = await session.scalar(
            select(func.min(LprIngestEvent.received_at)).where(
                LprIngestEvent.access_event_id == original_id
            )
        )
    if received_at is None:
        raise RecognitionAuthorizationDenied("A durable first recognition receipt is required.")
    return received_at


async def recognition_deadline_for_event(session: AsyncSession, event: AccessEvent, *, phone_gate: bool = False) -> datetime:
    received_at = await recognition_origin_for_event(session, event)
    if phone_gate:
        recovery = ((event.raw_payload or {}).get("direction_resolution") or {}).get("missed_exit_recovery") or {}
        checks = recovery.get("checks") or {}
        if (event.decision != AccessDecision.GRANTED or event.direction != AccessDirection.ENTRY
                or not event.vehicle_id or not event.person_id or recovery.get("method") != "phone_automatic"
                or checks.get("exact_plate") is not True or not checks.get("plate_captured_at")):
            raise RecognitionAuthorizationDenied("Verified resident phone recovery is required.")
        try:
            captured = datetime.fromisoformat(checks["plate_captured_at"])
        except (TypeError, ValueError) as exc:
            raise RecognitionAuthorizationDenied("Resident phone recovery has an invalid plate timestamp.") from exc
        if captured.tzinfo is None:
            raise RecognitionAuthorizationDenied("Resident phone recovery requires a timezone.")
        return min(event.occurred_at, captured, received_at) + PHONE_LOCATION_FOLLOWUP
    return recognition_deadline(event.occurred_at, received_at)


async def assert_current_recognition_authorization(
    session: AsyncSession,
    *,
    event_id: uuid.UUID | str,
    allow_vehicle_schedule_override: bool = False,
    now: datetime | None = None,
    phone_gate: bool = False,
) -> RecognitionDispatchCheckpoint:
    """Hold current authority through the caller's durable hardware checkpoint.

    Domain locks never surround provider I/O. Contending policy changes produce
    a definite pre-attempt denial rather than waiting in an inverse lock order.
    The returned deadline must also reach the command owner's begin_attempt.
    """
    return await _authorize(
        session,
        event_id=event_id,
        allow_vehicle_schedule_override=allow_vehicle_schedule_override,
        now=now,
        hardware=True,
        phone_gate=phone_gate,
    )


async def assert_current_recognition_domain_authorization(
    session: AsyncSession,
    *,
    event_id: uuid.UUID | str,
    allow_vehicle_schedule_override: bool = False,
    now: datetime | None = None,
) -> RecognitionDispatchCheckpoint:
    """Current identity/visitor authority for a durable operational notification.

    This cannot authorize hardware: it deliberately leaves dispatch age to the
    notification owner's existing 900-second limit. Captured origin provenance
    remains required; replay and unknown observations never acquire authority.
    """
    return await _authorize(
        session,
        event_id=event_id,
        allow_vehicle_schedule_override=allow_vehicle_schedule_override,
        now=now,
        hardware=False,
    )


async def _authorize(
    session: AsyncSession,
    *,
    event_id: uuid.UUID | str,
    allow_vehicle_schedule_override: bool,
    now: datetime | None,
    hardware: bool,
    phone_gate: bool = False,
) -> RecognitionDispatchCheckpoint:
    try:
        # RELEASE SAVEPOINT retains successful row locks until the outer attempt
        # transaction commits. A NOWAIT refusal rolls back just this checkpoint.
        async with session.begin_nested():
            return await _current_facts(
                session,
                event_id=event_id,
                allow_vehicle_schedule_override=allow_vehicle_schedule_override,
                now=now,
                hardware=hardware,
                phone_gate=phone_gate,
            )
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == "55P03":
            raise RecognitionAuthorizationDenied(
                "Current access authority is being changed; no new attempt was made."
            ) from exc
        raise


async def _current_facts(
    session: AsyncSession,
    *,
    event_id: uuid.UUID | str,
    allow_vehicle_schedule_override: bool,
    now: datetime | None,
    hardware: bool,
    phone_gate: bool = False,
) -> RecognitionDispatchCheckpoint:
    checked_at = now or await session.scalar(select(func.clock_timestamp()))
    try:
        identity = uuid.UUID(str(event_id))
    except (ValueError, TypeError, AttributeError) as exc:
        raise RecognitionAuthorizationDenied("A durable recognition event is required.") from exc
    event = await session.scalar(
        select(AccessEvent)
        .where(AccessEvent.id == identity)
        .execution_options(populate_existing=True)
    )
    if event is None:
        raise RecognitionAuthorizationDenied("Recognition event is no longer available.")
    payload = event.raw_payload if isinstance(event.raw_payload, dict) else {}
    if (
        "backfill" in event.source.casefold()
        or "backfill" in payload
        or payload.get("backfilled")
        or payload.get("skip_automation_actions")
    ):
        raise RecognitionAuthorizationDenied("Historical observations cannot initiate hardware.")
    deadline = await recognition_deadline_for_event(session, event, phone_gate=phone_gate)
    if hardware and checked_at > deadline:
        if phone_gate:
            raise RecognitionAuthorizationDenied("The resident phone arrival window expired.")
        raise RecognitionAuthorizationDenied("Recognition is older than 60 seconds.")
    visitor_id = None
    if event.vehicle_id:
        vehicle = await session.scalar(
            select(Vehicle)
            .options(defer(Vehicle.vehicle_photo_data_url, raiseload=True))
            .where(Vehicle.id == event.vehicle_id)
            .with_for_update(read=True, nowait=True)
            .execution_options(populate_existing=True)
        )
        owner = None
        if vehicle is not None and vehicle.person_id:
            owner = await session.scalar(
                select(Person)
                .options(defer(Person.profile_photo_data_url, raiseload=True))
                .where(Person.id == vehicle.person_id)
                .with_for_update(read=True, nowait=True)
                .execution_options(populate_existing=True)
            )
        if (
            vehicle is None
            or not vehicle.is_active
            or vehicle.registration_number != event.registration_number
            or vehicle.person_id != event.person_id
            or (vehicle.person_id and (owner is None or not owner.is_active))
        ):
            raise RecognitionAuthorizationDenied(
                "Vehicle or person identity is no longer authorized."
            )
        schedule_ids = {
            value for value in (vehicle.schedule_id, owner.schedule_id if owner else None) if value
        }
        if schedule_ids:
            await session.scalars(
                select(Schedule)
                .where(Schedule.id.in_(schedule_ids))
                .order_by(Schedule.id)
                .with_for_update(read=True, nowait=True)
                .execution_options(populate_existing=True)
            )
        if owner is not None:
            # New overrides only grant access. Lock all existing rows that could
            # grant this identity so their revocation cannot race the checkpoint.
            await session.scalars(
                select(ScheduleOverride)
                .where(ScheduleOverride.person_id == owner.id)
                .order_by(ScheduleOverride.id)
                .with_for_update(read=True, nowait=True)
                .execution_options(populate_existing=True)
            )
        await session.scalars(
            select(SystemSetting)
            .where(SystemSetting.key.in_(["site_timezone", "schedule_default_policy"]))
            .order_by(SystemSetting.key)
            .with_for_update(read=True, nowait=True)
            .execution_options(populate_existing=True)
        )
        # Refresh relationship snapshots after their authoritative rows are locked.
        vehicle = await session.scalar(
            recognition_vehicle().where(Vehicle.id == vehicle.id)
            .execution_options(populate_existing=True)
        )
        if vehicle is None:
            raise RecognitionAuthorizationDenied("Vehicle is no longer available.")
        config = await get_runtime_config_for_session(session)
        evaluation = await recognition_schedule(session, vehicle, checked_at, config)
        if not evaluation.allowed and not allow_vehicle_schedule_override:
            raise RecognitionAuthorizationDenied("Current vehicle permissions do not allow access.")
    else:
        visitor = payload.get(VISITOR_PASS_PAYLOAD_KEY)
        if (
            not isinstance(visitor, dict)
            or not visitor.get("id")
            or event.decision != AccessDecision.GRANTED
        ):
            raise RecognitionAuthorizationDenied("Unknown recognition cannot initiate hardware.")
        visitor_service = get_visitor_pass_service()
        validate_visitor = (
            visitor_service.assert_dispatch_validity
            if hardware
            else visitor_service.assert_arrival_notification_validity
        )
        visitor_id = await validate_visitor(
            session, event=event, visitor_pass_id=visitor["id"], checked_at=checked_at
        )
    return RecognitionDispatchCheckpoint(
        event.id, checked_at, deadline, event.vehicle_id, event.person_id, visitor_id
    )
