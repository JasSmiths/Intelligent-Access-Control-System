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
    NotificationRun,
    Person,
)
from app.modules.access_devices.base import admission_target
from app.services.access.delivery import (
    anomaly_notice_id,
    arrival_notice_id,
    device_audit_id,
    device_notice_id,
)
from app.services.access.event_reads import (
    EVENT_DETAIL,
    PublicAccessEvent,
    VisitOutcome,
    automatic_garages,
    public_event_payload,
)
from app.services.access.reads import KNOWN_VEHICLE_PLATE_MATCH_PAYLOAD_KEY
from app.services.access_device_commands import AccessDeviceCommandJournal
from app.services.access_device_outcomes import DeviceOutcome, device_outcome, recorded_delivery
from app.services.attention import Problem, attention_notice_id
from app.services.notification_runs import notification_reviews, review_filter

Tone = Literal["confirmed", "information", "pending", "failure"]
Opening = Literal["unverified", "verified", "observed later", "observed"]


class ActivityStep(BaseModel):
    kind: Literal["recognition", "direction", "access", "recovery", "gate", "garage", "presence", "notification", "alert"]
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
    late_gate_confirmation: bool = False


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
        if _object(match.get("protect_track")).get("frame_count") == 0:
            return ActivityStep(kind="recognition", text="The camera gave conflicting plate readings.")
        return ActivityStep(kind="recognition", text="More than one vehicle matched the camera reading.")
    if row["pass_conflict"]:
        return ActivityStep(kind="recognition", text="The visitor pass could not be reserved.")
    if row["schedule_source"] == "ambiguous_visitor_pass":
        return ActivityStep(kind="recognition", text="More than one visitor pass matched.")
    if event["visitor_pass_id"]:
        return ActivityStep(kind="recognition", text="A visitor pass matched.", tone="confirmed")
    if row["vehicle_id"]:
        if (outcome == "corrected" and match.get("protect_track")) or row["direction_source"] == "protect_plate_correction":
            return ActivityStep(kind="recognition", tone="confirmed",
                text="The camera read part of the plate. Later frames confirmed the full registration.")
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


def _opening(verified: bool, delivery: str, initial_state: str | None) -> Opening:
    # Reconciliation updates the final state, never the original provider receipt.
    if not verified:
        return "unverified"
    if delivery == "not_sent" or (delivery == "accepted" and initial_state in {"open", "opening"}):
        return "verified"
    return "observed later" if initial_state else "observed"


def _target_opening(target: Mapping[str, Any]) -> Opening:
    attempts = target.get("provider_receipts") or []
    initial = _object(attempts[-1]) if attempts else {}
    return _opening(bool(target.get("verified")), target.get("delivery", "unknown"), initial.get("state"))


def device_step(
    kind: Literal["gate", "garage"], label: str, *, opening: Opening = "unverified",
    delivery: str, reason: str | None = None, pending: bool = False, flagged: bool = False,
) -> ActivityStep:
    outcome = device_outcome(delivery, verified=opening != "unverified", reason_code=reason, pending=pending, overdue=flagged)
    tone: Tone = "information"
    if outcome == DeviceOutcome.VERIFIED:
        if opening == "verified":
            message, tone = "was confirmed open or opening.", "confirmed"
        else:
            when = " later" if opening == "observed later" else ""
            message = f"was seen open{when}. IACS couldn’t confirm what opened it."
    elif outcome == DeviceOutcome.ALREADY_SATISFIED:
        message, tone = "was already open or opening. No command was needed.", "confirmed"
    elif outcome == DeviceOutcome.SCHEDULED_SKIP:
        message = "opening was prevented by its schedule."
    elif outcome == DeviceOutcome.NOT_SENT:
        if kind == "garage" and not reason:
            return ActivityStep(kind=kind, text=f"{label} — No command was sent. The reason wasn’t recorded.")
        message, tone = "did not receive an opening command.", "failure"
    elif outcome == DeviceOutcome.REJECTED:
        message, tone = "rejected the opening request.", "failure"
    elif outcome == DeviceOutcome.UNVERIFIED:
        message, tone = "accepted the command but opening could not be verified.", "failure"
    elif outcome == DeviceOutcome.ACCEPTED:
        message, tone = "accepted the command. Opening has not been confirmed.", "pending"
    elif outcome == DeviceOutcome.PENDING:
        message, tone = "opening is awaiting confirmation.", "pending"
    else:
        message, tone = "opening could not be confirmed from the recorded evidence.", "failure"
    return ActivityStep(kind=kind, text=f"{label} {message}", tone=tone)


async def _gate(
    session: AsyncSession, visit: Mapping[str, Any], links: _Evidence,
) -> ActivityStep:
    movement_id = visit["journal_id"]
    query = select(GateCommandRecord).where(
        GateCommandRecord.access_event_id == visit["id"], GateCommandRecord.movement_saga_id == movement_id,
        GateCommandRecord.action == "open",
    )
    if visit["gate_command_id"]:
        query = query.where(GateCommandRecord.id == _identity(visit["gate_command_id"]))
    parents = (await session.scalars(query.limit(2))).all()
    if len(parents) != 1:
        return device_step("gate", "Main gate", delivery="unknown",
                           pending=not parents and visit["outcome"] == VisitOutcome.PENDING and Problem.GATE.identity(movement_id) not in links.incidents)
    parent = parents[0]
    metadata = _object(parent.command_metadata)
    plan = _object(metadata.get("target_plan"))
    targets = plan.get("targets")
    projection = None
    if isinstance(targets, list) and all(isinstance(_object(item).get("target_device_id"), str) for item in targets):
        projection = await AccessDeviceCommandJournal().gate_command_projection(session, parent)
    target = admission_target((projection or {}).get("target_receipts", []), plan.get("admission_target_device_id")) or {}
    delivery = target.get("delivery") or (projection or {}).get("delivery") or metadata.get("delivery") or (
        "accepted" if parent.accepted else "rejected" if parent.state.value == "rejected" else "unknown"
    )
    opening = _target_opening(target)
    links.late_gate_confirmation = (
        opening == "observed later" and visit["person_id"] is not None
        and _object(metadata.get("automatic_entry_precondition")).get("mode") == "fanout"
    )
    links.records.append(ActivityRecord(kind="gate", id=parent.id, label="Gate command",
                                  value=f"{delivery} · {opening}"))
    for item in (projection or {}).get("target_receipts", []):
        if command_id := _identity(item.get("command_id")):
            status = _target_opening(item) if item["verified"] else item["status"]
            links.records.append(ActivityRecord(kind="target", id=command_id, label=item["device_key"],
                                          value=f"{item['delivery']} · {status}"))
    links.notices.add(device_notice_id(parent.id, "gate"))
    links.audits.add(device_audit_id(parent.id, "gate"))
    return device_step("gate", "Main gate", opening=opening, delivery=delivery,
                       reason=target.get("reason_code"), pending=parent.state.value == "leased",
                       flagged=Problem.GATE.identity(parent.id) in links.incidents)


async def _recovery(
    session: AsyncSession, event_id: uuid.UUID, original_id: uuid.UUID | None,
) -> MissedExitRecoveryAttempt | None:
    attempt = MissedExitRecoveryAttempt
    query = select(attempt).options(load_only(
        attempt.id, attempt.event_id, attempt.recovery_event_id, attempt.owner_name, attempt.method,
        attempt.outcome, attempt.reason, attempt.timeline,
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
    if admin:
        links.records.append(ActivityRecord(kind="recovery", id=attempt.id, label="Return checks",
            value=f"{attempt.method} · {attempt.outcome} · {attempt.reason}".replace("_", " ")))
    if attempt.outcome == "departure":
        return
    # Admission updates the overall outcome. Only the linked decision proves the return.
    stage = "decision" if original else "phone_arrival" if attempt.method == "phone_automatic" else "resident_action"
    authorized = any(isinstance(item, dict) and item.get("stage") == stage and item.get("status") == "authorized"
                     for item in attempt.timeline or [])
    established = later or authorized
    summary.steps.append(ActivityStep(kind="recovery", text="An earlier departure was missing from the records."
        if established else "An earlier departure may have been missed."))
    if later:
        summary.steps.append(ActivityStep(kind="recovery", text="A separate recovery attempt followed."))
    elif attempt.outcome == "awaiting_resident":
        summary.steps.append(ActivityStep(kind="recovery", text="Waiting for the resident to confirm entry.", tone="pending"))
    elif attempt.outcome in {"denied", "expired", "revoked"}:
        summary.steps.append(ActivityStep(kind="recovery", text="The return could not be confirmed.", tone="failure"))
    elif not authorized:
        return
    elif attempt.method == "resident_confirmation":
        summary.steps.append(ActivityStep(kind="recovery", text="The resident confirmed the return.", tone="confirmed"))
    elif attempt.method == "phone_automatic":
        text = "Phone location confirmed the return." if admin else "The return was confirmed."
        summary.steps.append(ActivityStep(kind="recovery", text=text, tone="confirmed"))
    elif attempt.method == "camera_automatic":
        summary.steps.append(ActivityStep(kind="recovery", text="Camera movement confirmed the return.", tone="confirmed"))


async def _supporting_records(
    session: AsyncSession, event: PublicAccessEvent, summary: ActivitySummary,
    links: _Evidence,
) -> None:
    event_id = uuid.UUID(event["id"])
    links.notices.add(arrival_notice_id(event_id))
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
    runs = (await session.execute(select(
        NotificationRun.id, NotificationRun.trigger_event, NotificationRun.status,
        NotificationRun.delivered_count, NotificationRun.failed_count, review_filter().label("uncertain"),
    ).where(NotificationRun.id.in_(links.notices)).order_by(NotificationRun.queued_at, NotificationRun.id))).all()
    reviews = await notification_reviews(session, {run.id for run in runs if run.uncertain})
    for run in runs:
        label = "Delivery uncertain" if run.uncertain else run.status.replace("_", " ")
        links.records.append(ActivityRecord(kind="notification", id=run.id,
            label=run.trigger_event.replace("_", " ").capitalize(),
            value=f"{label} · {run.delivered_count} accepted · {run.failed_count} failed"))
        if run.uncertain:
            if reviews.get(run.id) == "open":
                summary.steps.append(ActivityStep(kind="notification", text="A notification outcome needs review.", tone="pending"))
            else:
                prefix = "Notification reviewed." if run.id in reviews else "Historical notification."
                summary.steps.append(ActivityStep(kind="notification", text=f"{prefix} Delivery remains uncertain."))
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
    query = EVENT_DETAIL.add_columns(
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
    ).where(AccessEvent.id == event_id)
    row = (await session.execute(query)).mappings().one_or_none()
    if row is None:
        return None
    event = public_event_payload(row, admin=admin)
    movement_id = row["journal_id"] if row["links"] == 1 else None
    status = row["admission_status"] if movement_id else None
    attempt = await _recovery(session, event_id, _identity(row["original_event"]))
    subject = (attempt.owner_name if attempt else row["person_name"]) or event["visitor_name"] or event["registration_number"]
    denied, departure = event["decision"] == "denied", event["direction"] == "exit"
    manual = event["outcome"] == VisitOutcome.HISTORICAL and event["source"] == "operator_reported_backfill"
    history_label = "Manual" if manual else "Historical"
    title = {
        VisitOutcome.DENIED: "· Access denied",
        VisitOutcome.DEPARTURE: "departed",
        VisitOutcome.EXTERNAL: "· External departure" if departure else "· External admission",
        VisitOutcome.HISTORICAL: f"· {history_label} {'departure' if departure else 'arrival'}",
        VisitOutcome.CONFIRMED: "arrived",
        VisitOutcome.FAILED: "· Entry failed",
        VisitOutcome.PENDING: "· Awaiting confirmation",
        VisitOutcome.SUPPRESSED: "· Suppressed",
        VisitOutcome.UNKNOWN: "· Outcome uncertain",
    }[event["outcome"]]
    summary = ActivitySummary(title=f"{subject} {title}", steps=[] if manual else [_recognition(event, row)])
    steps = summary.steps
    detail: ActivityDetail = {**event, "activity": summary}
    links = _Evidence()
    incidents = await session.execute(select(
        Anomaly.id, Anomaly.resolved_at, Anomaly.context["confirmed_registration_number"].astext,
    ).where(
        Anomaly.event_id == event_id).order_by(Anomaly.resolved_at.asc().nulls_first(), Anomaly.id).limit(64))
    for identity, resolved_at, confirmed_plate in incidents:
        if denied and confirmed_plate:
            steps[0] = ActivityStep(kind="recognition", text=(
                f"The camera read part of the plate. It confirmed {confirmed_plate} after the decision."
            ))
        if resolved_at is None:
            links.incidents.add(identity)
        if admin:
            links.notices.update((anomaly_notice_id(identity), attention_notice_id(identity)))
    if attempt:
        _describe_recovery(summary, attempt, event_id, admin, links)
        if attempt.recovery_event_id in (None, event_id):
            links.notices.add(uuid.uuid5(attempt.id, "resident-apology"))
    if event["outcome"] == VisitOutcome.HISTORICAL:
        origin = "Recorded manually" if manual else "Recovered from camera history"
        steps.append(ActivityStep(kind="access", text=f"{origin}. No device command was issued."))
    elif event["outcome"] == VisitOutcome.EXTERNAL:
        steps.append(ActivityStep(kind="access", text="This departure was linked to an external admission."
            if departure else "The gate was opened outside IACS. No automatic command was issued."))
    elif denied:
        scheduled = row["schedule_allowed"] == "false" and row["schedule_source"] in {"vehicle", "person", "default", "override"}
        steps.append(ActivityStep(kind="access", tone="failure",
            text="The access schedule prevented entry." if scheduled else "Automatic entry was not authorised."))
    elif event["outcome"] == VisitOutcome.DEPARTURE:
        steps.append(ActivityStep(kind="direction", text="The camera recorded a departure.", tone="confirmed"))
    elif event["outcome"] == VisitOutcome.UNKNOWN:
        steps.append(ActivityStep(kind="access", text="The records do not establish a single outcome.", tone="pending"))
    elif event["outcome"] != VisitOutcome.SUPPRESSED:
        if row["direction_source"] == "gate_state" and row["gate_state"] == "closed":
            steps.append(ActivityStep(kind="direction", text="The closed gate indicated an arrival."))
        steps.append(ActivityStep(kind="access", text="Entry was authorised.", tone="confirmed"))
        if movement_id:
            steps.append(await _gate(session, row, links))

    garages = (await session.execute(automatic_garages(event_id))).all()
    for garage in garages[:32]:
        delivery = recorded_delivery(garage.state, garage.accepted)
        label = garage.label or "Garage"
        opening = _opening(garage.state == "verified", delivery, garage.initial_state)
        steps.append(device_step("garage", label, opening=opening,
            reason=garage.reason_code, delivery=delivery, flagged=Problem.GARAGE.identity(garage.id) in links.incidents,
            pending=garage.state in {"prepared", "attempting"}))
        links.records.append(ActivityRecord(kind="garage", id=garage.id, label=label,
            value=(garage.reason_code or (opening if garage.state == "verified" else garage.state)).replace("_", " ")))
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
                                 delivery=interruption.outcome, reason="interrupted"))
    if links.late_gate_confirmation and not any(step.kind == "garage" for step in steps):
        steps.append(ActivityStep(kind="garage", text="No automatic garage command was sent because gate confirmation came too late."))

    result = None
    if movement_id:
        links.records.insert(0, ActivityRecord(kind="movement", id=movement_id,
            label="Movement", value=(status or row["journal_state"].value).replace("_", " ")))
        admission = (await session.execute(select(
            AuditLog.id, AuditLog.metadata_["presence_result"].astext.label("result"),
        ).where(AuditLog.target_entity == "MovementSaga", AuditLog.target_id == str(movement_id),
                AuditLog.action == "movement.admission.finalized",
                AuditLog.metadata_["access_event_id"].astext == str(event_id))
            .order_by(AuditLog.timestamp.desc(), AuditLog.id.desc()).limit(1))).first()
        if admission:
            result = admission.result
            links.audits.add(admission.id)
        elif row["presence_committed"]:
            result = "applied"
    steps.append(_presence(event["direction"], status, result, bool(row["person_id"]) and not denied))
    outstanding = event["open_anomaly_count"]
    if outstanding:
        label = "alert needs" if outstanding == 1 else "alerts need"
        steps.append(ActivityStep(kind="alert", text=f"{outstanding} open {label} attention.", tone="pending"))
    resolved = event["anomaly_count"] - outstanding
    if resolved:
        label = "alert was" if resolved == 1 else "alerts were"
        steps.append(ActivityStep(kind="alert", text=f"{resolved} {label} resolved."))
    if admin:
        await _supporting_records(session, event, summary, links)
        detail["evidence"] = links.records
    return detail
