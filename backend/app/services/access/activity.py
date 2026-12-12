"""Explain one recorded visit. No live state, provider calls or time-based joins."""
from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, NotRequired

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.models import (
    AccessEvent,
    Anomaly,
    AuditLog,
    GateCommandRecord,
    MissedExitRecoveryAttempt,
    MovementSagaRecord,
    NotificationRun,
    Person,
)
from app.services.access.delivery import (
    anomaly_notice_id,
    arrival_notice_id,
    device_audit_id,
    device_notice_id,
)
from app.services.access.event_reads import (
    PublicAccessEvent,
    automatic_garages,
    public_event_payload,
    public_event_query,
)
from app.services.access.reads import KNOWN_VEHICLE_PLATE_MATCH_PAYLOAD_KEY
from app.services.access_device_commands import AccessDeviceCommandJournal
from app.services.attention import Problem, attention_notice_id

Tone = Literal["confirmed", "information", "pending", "failure"]


class ActivityStep(BaseModel):
    kind: Literal["recognition", "direction", "access", "recovery", "gate", "garage", "presence", "notification"]
    text: str
    tone: Tone = "information"


class ActivitySummary(BaseModel):
    title: str
    steps: list[ActivityStep]
    related_event_id: uuid.UUID | None = None
    related_label: str | None = None


class ActivityRecord(BaseModel):
    kind: Literal["movement", "gate", "target", "garage", "recovery", "notification", "audit"]
    id: uuid.UUID
    label: str
    value: str


@dataclass
class _Evidence:
    records: list[ActivityRecord] = field(default_factory=list)
    notices: set[uuid.UUID] = field(default_factory=set)
    audits: set[uuid.UUID] = field(default_factory=set)
    incidents: set[uuid.UUID] = field(default_factory=set)


class ActivityDetail(PublicAccessEvent):
    activity: ActivitySummary
    evidence: NotRequired[list[ActivityRecord]]


def _identity(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _object(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _recognition(event: PublicAccessEvent, row: Mapping[str, Any]) -> ActivityStep:
    match = _object(row["match"])
    outcome = match.get("outcome")
    if outcome == "ambiguous":
        return ActivityStep(kind="recognition", text="More than one vehicle matched the camera reading.")
    if row["pass_conflict"]:
        return ActivityStep(kind="recognition", text="The visitor pass could not be reserved.")
    if row["schedule_source"] == "ambiguous_visitor_pass":
        return ActivityStep(kind="recognition", text="More than one visitor pass matched.")
    if event["visitor_pass_id"]:
        return ActivityStep(kind="recognition", text="A visitor pass matched.", tone="confirmed")
    if row["vehicle_id"]:
        corrected = outcome == "corrected" or match.get("exact") is False
        return ActivityStep(kind="recognition", tone="confirmed",
            text="The camera reading was corrected to a registered vehicle." if corrected
            else "The camera recognised the vehicle.")
    return ActivityStep(kind="recognition", text="No registered vehicle was identified.")


def _presence(direction: str, status: str | None, result: str | None, applicable: bool) -> ActivityStep:
    if result in {"applied", "already_applied"}:
        where = "inside" if direction == "entry" else "away"
        return ActivityStep(kind="presence", text=f"Presence was updated to {where}.", tone="confirmed")
    if result in {"stale", "legacy_equal_time"}:
        return ActivityStep(kind="presence", text="Presence stayed unchanged because a newer or simultaneous record existed.")
    if status == "pending" and applicable:
        return ActivityStep(kind="presence", text="Presence is waiting for admission confirmation.", tone="pending")
    if not applicable or result == "ineligible" or status == "denied":
        return ActivityStep(kind="presence", text="No presence update applied to this visit.")
    return ActivityStep(kind="presence", text="The presence outcome was not recorded.", tone="pending")


def device_step(
    kind: Literal["gate", "garage"], label: str, *, verified: bool,
    delivery: str, reason: str | None = None, pending: bool = False, flagged: bool = False,
) -> ActivityStep:
    tone: Tone = "information"
    if verified:
        message, tone = "was confirmed open or opening.", "confirmed"
        if delivery == "not_sent":
            message = "was already open or opening. No command was needed."
    elif delivery == "not_sent" and reason == "outside_schedule":
        message = "opening was prevented by its schedule."
    elif delivery == "not_sent":
        message, tone = "did not receive an opening command.", "failure"
    elif delivery == "rejected":
        message, tone = "rejected the opening request.", "failure"
    elif flagged and delivery == "accepted":
        message, tone = "accepted the command but opening could not be verified.", "failure"
    elif delivery == "accepted":
        message, tone = "accepted the command. Opening has not been confirmed.", "pending"
    elif pending:
        message, tone = "opening is awaiting confirmation.", "pending"
    else:
        message, tone = "opening could not be confirmed from the recorded evidence.", "failure"
    return ActivityStep(kind=kind, text=f"{label} {message}", tone=tone)


async def _gate(
    session: AsyncSession, event_id: uuid.UUID, saga: MovementSagaRecord,
    links: _Evidence,
) -> ActivityStep:
    evidence = _object(saga.admission_evidence)
    query = select(GateCommandRecord).where(
        GateCommandRecord.access_event_id == event_id, GateCommandRecord.movement_saga_id == saga.id,
        GateCommandRecord.action == "open",
    )
    if evidence.get("gate_command_id"):
        query = query.where(GateCommandRecord.id == _identity(evidence["gate_command_id"]))
    parents = (await session.scalars(query.limit(2))).all()
    verified = saga.admission_status == "verified" and bool(evidence)
    if len(parents) != 1:
        return device_step("gate", "Main gate", verified=verified, delivery="unknown",
                           pending=not parents and saga.admission_status == "pending" and Problem.GATE.identity(saga.id) not in links.incidents)
    parent = parents[0]
    metadata = _object(parent.command_metadata)
    plan = _object(metadata.get("target_plan"))
    targets = plan.get("targets")
    projection = None
    if isinstance(targets, list) and all(isinstance(_object(item).get("target_device_id"), str) for item in targets):
        projection = await AccessDeviceCommandJournal().gate_command_projection(session, parent)
    target: dict[str, Any] = next((item for item in (projection or {}).get("target_receipts", [])
                   if item.get("target_device_id") == plan.get("admission_target_device_id")), {})
    delivery = target.get("delivery") or (projection or {}).get("delivery") or metadata.get("delivery") or (
        "accepted" if parent.accepted else "rejected" if parent.state.value == "rejected" else "unknown"
    )
    verified = verified or bool((projection or {}).get("admission_verified"))
    links.records.append(ActivityRecord(kind="gate", id=parent.id, label="Gate command",
                                  value=f"{delivery} · {'verified' if verified else 'unverified'}"))
    for item in (projection or {}).get("target_receipts", []):
        if command_id := _identity(item.get("command_id")):
            links.records.append(ActivityRecord(kind="target", id=command_id, label=item["device_key"],
                                          value=f"{item['delivery']} · {item['status']}"))
    links.notices.add(device_notice_id(parent.id, "gate"))
    links.audits.add(device_audit_id(parent.id, "gate"))
    return device_step("gate", "Main gate", verified=verified, delivery=delivery,
                       reason=target.get("reason_code"), pending=parent.state.value == "leased",
                       flagged=Problem.GATE.identity(parent.id) in links.incidents)


async def _recovery(
    session: AsyncSession, event_id: uuid.UUID, original_id: uuid.UUID | None,
) -> MissedExitRecoveryAttempt | None:
    attempt = MissedExitRecoveryAttempt
    query = select(attempt).options(load_only(
        attempt.id, attempt.event_id, attempt.recovery_event_id, attempt.owner_name, attempt.method,
        attempt.outcome, attempt.reason, attempt.notification,
    )).where(attempt.event_id == (original_id or event_id))
    if original_id:
        query = query.where(attempt.recovery_event_id == event_id)
    return await session.scalar(query)


def _describe_recovery(
    summary: ActivitySummary, attempt: MissedExitRecoveryAttempt, event_id: uuid.UUID,
    admin: bool, links: _Evidence,
) -> None:
    original = event_id == attempt.event_id
    later = original and attempt.recovery_event_id is not None
    if later or not original:
        summary.related_event_id = attempt.recovery_event_id if original else attempt.event_id
        summary.related_label = "View later recovery" if original else "View original attempt"
    if attempt.outcome == "departure":
        return
    established = later or attempt.method in {"resident_confirmation", "phone_automatic", "camera_automatic"}
    summary.steps.append(ActivityStep(kind="recovery", text="An earlier departure was missing from the records."
        if established else "An earlier departure may have been missed."))
    if later:
        summary.steps.append(ActivityStep(kind="recovery", text="A separate recovery attempt followed."))
    elif attempt.outcome == "awaiting_resident":
        summary.steps.append(ActivityStep(kind="recovery", text="Waiting for the resident to confirm entry.", tone="pending"))
    elif attempt.outcome in {"denied", "expired", "revoked"}:
        summary.steps.append(ActivityStep(kind="recovery", text="The return could not be confirmed.", tone="failure"))
    elif attempt.method == "resident_confirmation":
        summary.steps.append(ActivityStep(kind="recovery", text="The resident confirmed the return.", tone="confirmed"))
    elif attempt.method == "phone_automatic" and attempt.outcome == "authorized":
        text = "Phone location confirmed the return." if admin else "The return was confirmed."
        summary.steps.append(ActivityStep(kind="recovery", text=text, tone="confirmed"))
    elif attempt.method == "camera_automatic":
        summary.steps.append(ActivityStep(kind="recovery", text="Camera movement confirmed the return.", tone="confirmed"))
    if admin:
        links.records.append(ActivityRecord(kind="recovery", id=attempt.id, label="Return checks",
            value=f"{attempt.method} · {attempt.outcome} · {attempt.reason}".replace("_", " ")))
        for key in ("delivery_id", "expiry_delivery_id", "apology_delivery_id", "busy_delivery_id"):
            if identity := _identity(_object(attempt.notification).get(key)):
                links.notices.add(identity)


async def _supporting_records(
    session: AsyncSession, event: PublicAccessEvent, summary: ActivitySummary,
    links: _Evidence,
) -> None:
    event_id = uuid.UUID(event["id"])
    links.notices.add(arrival_notice_id(event_id))
    for anomaly in links.incidents:
        links.notices.update((anomaly_notice_id(anomaly), attention_notice_id(anomaly)))
    if visitor_id := _identity(event["visitor_pass_id"]):
        visitor_audits = await session.scalars(select(AuditLog.id).where(
            AuditLog.target_entity == "VisitorPass", AuditLog.target_id == str(visitor_id),
            AuditLog.metadata_["access_event_id"].astext == str(event_id),
            AuditLog.action.in_(["visitor_pass.arrival_linked", "visitor_pass.departure_linked"]),
        ).order_by(AuditLog.timestamp.desc(), AuditLog.id.desc()).limit(2))
        for link in visitor_audits:
            links.audits.add(link)
            for trigger in ("visitor_pass_used", "visitor_pass_vehicle_arrived", "visitor_pass_vehicle_exited"):
                links.notices.add(uuid.uuid5(link, "visitor.notification:" + trigger))
    runs = await session.execute(select(
        NotificationRun.id, NotificationRun.trigger_event, NotificationRun.status,
        NotificationRun.delivered_count, NotificationRun.failed_count,
    ).where(NotificationRun.id.in_(links.notices)).order_by(NotificationRun.queued_at, NotificationRun.id))
    for run in runs:
        links.records.append(ActivityRecord(kind="notification", id=run.id,
            label=run.trigger_event.replace("_", " ").capitalize(),
            value=f"{run.status.replace('_', ' ')} · {run.delivered_count} accepted · {run.failed_count} failed"))
        if run.status == "review_required":
            summary.steps.append(ActivityStep(kind="notification", text="A notification outcome needs review.", tone="pending"))
        elif run.failed_count or run.status == "failed":
            summary.steps.append(ActivityStep(kind="notification", text="A notification failed to send.", tone="failure"))
        elif run.status == "provider_accepted" and run.delivered_count:
            summary.steps.append(ActivityStep(kind="notification", text="The provider accepted a notification.", tone="confirmed"))
    if links.audits:
        links_query = select(AuditLog.id, AuditLog.action, AuditLog.outcome).where(AuditLog.id.in_(links.audits))
        for audit in await session.execute(links_query.order_by(AuditLog.timestamp, AuditLog.id)):
            links.records.append(ActivityRecord(kind="audit", id=audit.id, label=audit.action, value=audit.outcome))


async def activity_detail(
    session: AsyncSession, event_id: uuid.UUID, *, admin: bool,
) -> ActivityDetail | None:
    raw = AccessEvent.raw_payload
    query = public_event_query().add_columns(
        AccessEvent.vehicle_id, AccessEvent.person_id,
        select(Person.display_name).where(Person.id == AccessEvent.person_id).correlate(AccessEvent)
        .scalar_subquery().label("person_name"),
        raw["best"][KNOWN_VEHICLE_PLATE_MATCH_PAYLOAD_KEY].label("match"),
        raw["visitor_reservation"]["status"].astext.label("pass_conflict"),
        raw["schedule"]["source"].astext.label("schedule_source"),
        raw["schedule"]["allowed"].astext.label("schedule_allowed"),
        raw["direction_resolution"]["source"].astext.label("direction_source"),
        raw["direction_resolution"]["gate_observation"]["state"].astext.label("gate_state"),
        raw["resident_recovery"]["original_event_id"].astext.label("original_event"),
        raw["backfilled"].astext.label("backfilled"),
    ).where(AccessEvent.id == event_id)
    row = (await session.execute(query)).mappings().one_or_none()
    if row is None:
        return None
    event = public_event_payload(row)
    movement_id = _identity((event["movement_saga"] or {}).get("id"))
    saga = await session.scalar(select(MovementSagaRecord).options(load_only(
        MovementSagaRecord.id, MovementSagaRecord.admission_status, MovementSagaRecord.admission_evidence,
        MovementSagaRecord.presence_committed, MovementSagaRecord.state,
    )).where(
        MovementSagaRecord.id == movement_id, MovementSagaRecord.access_event_id == event_id,
    )) if movement_id else None
    status = saga.admission_status if saga else None
    external = bool(event["external_admission_mode"])
    history = not external and (
        status == "historical" or row["backfilled"] == "true"
    )
    attempt = await _recovery(session, event_id, _identity(row["original_event"]))
    subject = (attempt.owner_name if attempt else row["person_name"]) or event["visitor_name"] or event["registration_number"]
    denied, departure = event["decision"] == "denied", event["direction"] == "exit"
    if denied:
        title = f"{subject} · Access denied"
    elif departure:
        title = f"{subject} departed"
    elif external:
        title = f"{subject} · External admission"
    elif (status == "verified" and saga and saga.admission_evidence) or history:
        title = f"{subject} arrived"
    else:
        title = f"{subject} · Arrival detected"
    summary = ActivitySummary(title=title, steps=[_recognition(event, row)])
    detail: ActivityDetail = {**event, "activity": summary}
    links = _Evidence(incidents=set(await session.scalars(
        select(Anomaly.id).where(Anomaly.event_id == event_id).order_by(Anomaly.id).limit(64)
    )))
    steps = summary.steps
    if attempt:
        _describe_recovery(summary, attempt, event_id, admin, links)
        if attempt.recovery_event_id in (None, event_id):
            links.notices.add(uuid.uuid5(attempt.id, "resident-apology"))
    if history:
        steps.append(ActivityStep(kind="access", text="Recovered from camera history. No device command was issued."))
    elif external:
        steps.append(ActivityStep(kind="access", text="This departure was linked to an external admission."
            if departure else "The gate was opened outside IACS. No automatic command was issued."))
    elif denied:
        scheduled = row["schedule_allowed"] == "false" and row["schedule_source"] in {"vehicle", "person", "default", "override"}
        steps.append(ActivityStep(kind="access", tone="failure",
            text="The access schedule prevented entry." if scheduled else "Automatic entry was not authorised."))
    elif departure:
        steps.append(ActivityStep(kind="direction", text="The camera recorded a departure.", tone="confirmed"))
    else:
        if row["direction_source"] == "gate_state" and row["gate_state"] == "closed":
            steps.append(ActivityStep(kind="direction", text="The closed gate indicated an arrival."))
        steps.append(ActivityStep(kind="access", text="Entry was authorised.", tone="confirmed"))
        if saga:
            steps.append(await _gate(session, event_id, saga, links))
        else:
            steps.append(ActivityStep(kind="gate", text="There is no single movement record to confirm the gate outcome.", tone="pending"))

    garages = (await session.execute(automatic_garages(event_id))).all()
    for garage in garages[:32]:
        delivery = "accepted" if garage.accepted else "not_sent" if garage.state == "verified" and garage.accepted is False else garage.state
        label = garage.label or "Garage"
        steps.append(device_step("garage", label, verified=garage.state == "verified",
            reason=garage.reason_code, delivery=delivery, flagged=Problem.GARAGE.identity(garage.id) in links.incidents,
            pending=garage.state in {"prepared", "attempting"}))
        links.records.append(ActivityRecord(kind="garage", id=garage.id, label=label,
            value=(garage.reason_code or garage.state).replace("_", " ")))
        links.notices.add(device_notice_id(garage.id, "garage"))
        links.audits.add(device_audit_id(garage.id, "garage"))
    if len(garages) > 32:
        steps.append(ActivityStep(kind="garage", text="Additional garage records are available in command history."))
    interrupted = await session.execute(select(AuditLog.id, AuditLog.target_label, AuditLog.outcome).where(
        AuditLog.target_entity == "AccessEvent", AuditLog.target_id == str(event_id),
        AuditLog.action == "garage_door.automatic.interrupted",
    ).order_by(AuditLog.timestamp, AuditLog.id).limit(32))
    for interruption in interrupted:
        links.audits.add(interruption.id)
        steps.append(device_step("garage", interruption.target_label or "Garage",
                                 verified=False, delivery=interruption.outcome))

    result = None
    if saga:
        links.records.insert(0, ActivityRecord(kind="movement", id=saga.id,
            label="Movement", value=(status or saga.state.value).replace("_", " ")))
        admission = (await session.execute(select(
            AuditLog.id, AuditLog.metadata_["presence_result"].astext.label("result"),
        ).where(AuditLog.target_entity == "MovementSaga", AuditLog.target_id == str(saga.id),
                AuditLog.action == "movement.admission.finalized",
                AuditLog.metadata_["access_event_id"].astext == str(event_id))
            .order_by(AuditLog.timestamp.desc(), AuditLog.id.desc()).limit(1))).first()
        if admission:
            result = admission.result
            links.audits.add(admission.id)
        elif saga.presence_committed:
            result = "applied"
    steps.append(_presence(event["direction"], status, result, bool(row["person_id"]) and not denied))
    if admin:
        await _supporting_records(session, event, summary, links)
        detail["evidence"] = links.records
    return detail
