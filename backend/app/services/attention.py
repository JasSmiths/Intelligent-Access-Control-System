"""Operational faults join their source transaction. Only new incidents can notify."""
from __future__ import annotations

import uuid
from enum import StrEnum
from typing import Any, Protocol

from sqlalchemy import case, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models import AccessEvent, Anomaly, NotificationRule, Person, Vehicle, VisitorPass
from app.models.enums import AccessDecision, AnomalySeverity, AnomalyType
from app.modules.notifications.base import NotificationContext
from app.services.event_bus import event_bus
from app.services.workflows.catalog import ATTENTION_TRIGGER
from app.services.workflows.notification_payloads import notification_context_payload

PLATE_DENIED = "Unauthorised Plate, Access Denied"
PLATE_ADMITTED = "Unauthorised Plate, Admitted Externally"
# Only a textual registration is a public search key. Older alerts may
# instead rely on their linked event, and the rest of the context is private.
ALERT_CONTEXT_PLATE = case((
    func.jsonb_typeof(Anomaly.context["registration_number"]) == "string",
    func.nullif(Anomaly.context["registration_number"].astext, ""),
))


def alert_message(row: Anomaly) -> str:
    if row.anomaly_type == AnomalyType.UNAUTHORIZED_PLATE:
        return PLATE_ADMITTED if row.message == PLATE_ADMITTED else PLATE_DENIED
    return row.message


def observation_alerts(
    event: AccessEvent, person: Person | None, vehicle: Vehicle | None, *,
    visitor_pass: VisitorPass | None, snapshot: dict[str, Any] | None,
    external_admission: dict[str, Any] | None = None, backfilled: bool = False,
) -> list[Anomaly]:
    """Shared plate and schedule evidence. Only the live owner checks current presence."""
    context: dict[str, Any] = {"backfilled": True} if backfilled else {}
    if vehicle is None:
        mode = str((external_admission or {}).get("mode") or "").strip().lower()
        if visitor_pass or mode == "departure":
            return []
        context["registration_number"] = event.registration_number
        if snapshot:
            context["snapshot"] = snapshot
        if mode == "arrival":
            context["external_admission"] = external_admission
        return [Anomaly(event=event, anomaly_type=AnomalyType.UNAUTHORIZED_PLATE,
                        severity=AnomalySeverity.WARNING, context=context,
                        message=PLATE_ADMITTED if mode == "arrival" else PLATE_DENIED)]
    # A failed return verification is not a failed schedule evaluation.
    if event.decision != AccessDecision.DENIED or ((event.raw_payload or {}).get("schedule") or {}).get("allowed") is not False:
        return []
    subject = person.display_name if person else event.registration_number
    context.update(person_id=str(person.id) if person else None, vehicle_id=str(vehicle.id))
    reason = "schedule or access policy" if backfilled else "schedule"
    return [Anomaly(event=event, anomaly_type=AnomalyType.OUTSIDE_SCHEDULE,
                    severity=AnomalySeverity.WARNING, context=context,
                    message=f"{subject} was denied by {reason}.")]


class Problem(StrEnum):
    GATE = "gate"
    GARAGE = "garage"
    DEVICE = "device"
    RECOVERY = "recovery"
    INTEGRATION = "integration"
    NOTIFICATION = "notification"

    def identity(self, origin: uuid.UUID) -> uuid.UUID:
        return uuid.uuid5(origin, f"needs_attention.{self.value}")


class NotificationQueue(Protocol):
    async def enqueue_in_session(
        self, session: AsyncSession, context: dict[str, Any], *, run_id: uuid.UUID,
    ) -> uuid.UUID: ...


async def report_problem(
    session: AsyncSession, problem: Problem, origin: uuid.UUID, message: str, *,
    event_id: uuid.UUID | None = None, component: str | None = None,
    queue: NotificationQueue | None = None, covered_mobile: str | None = None,
    specific: NotificationContext | None = None, notice_id: uuid.UUID | None = None,
) -> bool:
    """Persist one incident, including when external delivery is disabled.

    A specific device/integration rule and the optional household rule share
    one delivery plan. Re-reading a resolved receipt cannot reopen its incident.
    """
    identity = problem.identity(origin)
    severity = AnomalySeverity.CRITICAL if problem in {Problem.GATE, Problem.GARAGE} else AnomalySeverity.WARNING
    inserted = await session.scalar(
        insert(Anomaly).values(
            id=identity, event_id=event_id, anomaly_type=AnomalyType.OPERATIONAL,
            severity=severity, message=message,
            context={"problem": problem.value, "origin_id": str(origin), "component": component},
        ).on_conflict_do_nothing(index_elements=[Anomaly.id]).returning(Anomaly.id)
    )
    if not inserted:
        return False
    session.info["alerts_changed"] = True
    if queue is not None:
        rule = await session.scalar(select(NotificationRule.id).where(
            NotificationRule.trigger_event == ATTENTION_TRIGGER, NotificationRule.is_active.is_(True),
        ))
        if specific is not None or rule:
            context = specific or NotificationContext(
                ATTENTION_TRIGGER, "Needs attention", severity.value, {"message": message},
            )
            payload = notification_context_payload(context)
            if event_id:
                payload["facts"]["access_event_id"] = str(event_id)
            if rule:
                payload["facts"]["attention_rule_id"] = str(rule)
                payload["facts"]["attention_alert_id"] = str(identity)
                if covered_mobile:
                    payload["attention_covered_mobile"] = covered_mobile
            await queue.enqueue_in_session(session, payload, run_id=notice_id or attention_notice_id(identity))
    return True


def attention_notice_id(alert_id: uuid.UUID) -> uuid.UUID:
    return uuid.uuid5(alert_id, "needs_attention.notice")


async def resolve_problem(
    session: AsyncSession, problem: Problem, origin: uuid.UUID, note: str,
) -> bool:
    updated = await session.scalar(
        update(Anomaly).where(
            Anomaly.id == problem.identity(origin), Anomaly.anomaly_type == AnomalyType.OPERATIONAL,
            Anomaly.resolved_at.is_(None),
        ).values(resolved_at=func.clock_timestamp(), resolution_note=note)
        .returning(Anomaly.id)
    )
    if updated is not None:
        session.info["alerts_changed"] = True
    return updated is not None


async def commit_with_alerts(session: AsyncSession) -> None:
    """For transactions without an existing event publication. No provider access."""
    await session.commit()
    if session.info.pop("alerts_changed", False):
        try:
            await event_bus.publish("alerts.updated", {})
        except Exception:  # noqa: BLE001 - The durable alert is already committed.
            get_logger(__name__).warning("alert_hint_unavailable")
