"""Movement review and receipts. Repairs request reconciliation, never hardware."""

import uuid
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.logging import get_logger
from app.models import GateCommandRecord, MovementSagaRecord, User
from app.models.enums import AccessDecision, AccessDirection, MovementSagaState
from app.services.access.publication import mark_public_event_changed_in_session
from app.services.event_bus import event_bus
from app.services.movement_ledger import (
    get_movement_ledger_repository,
    movement_saga_summary,
    utc_now,
)
from app.services.mutation_context import load_active_admin
from app.services.telemetry import TELEMETRY_CATEGORY_ACCESS, actor_from_user, write_audit_log
from app.services.type_helpers import as_dict

logger = get_logger(__name__)
ReviewTarget = Literal["event", "movement"]


async def request_reconciliation(
    session: AsyncSession, user: User, target: ReviewTarget, identity: uuid.UUID, reason: str | None,
) -> dict[str, Any]:
    ledger = get_movement_ledger_repository()
    event = None
    if target == "event":
        detail = reason or "Operator requested historical movement reconciliation."
        event, row = await ledger.event_repair_target_in_session(session, identity, detail=detail)
    else:
        detail = reason or "Operator requested movement reconciliation."
        movement = await session.scalar(
            select(MovementSagaRecord)
            .options(selectinload(MovementSagaRecord.gate_commands))
            .where(MovementSagaRecord.id == identity)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if movement is None:
            raise LookupError("Movement saga was not found.")
        row = movement

    # Recheck after waiting for the movement, without serialising concurrent
    # requests for the same operator before the nonblocking repair lock.
    admin = await load_active_admin(session, user.id, auth_version=user.auth_session_version)
    actor = actor_from_user(admin)
    before = movement_payload(row, include_history=True)
    changed = await ledger.transition_movement_saga(
        session, row, MovementSagaState.RECONCILIATION_REQUIRED,
        detail=detail, reconciliation_required=True,
        failure_detail=detail if row.state == MovementSagaState.FAILED else None,
        access_event_id=event.id if event else None,
        gate_command_required=(
            event.decision == AccessDecision.GRANTED and event.direction == AccessDirection.ENTRY
        ) if event else None,
        decision_payload={"reason": detail, "historical_repair": True} if event else None,
    )
    if not changed:
        # Suppressed readings keep their original terminal state and explanation.
        row.reconciliation_required = True
        row.failure_detail = row.failure_detail or detail
        row.updated_at = utc_now()
        await session.flush()
        if row.access_event_id is not None:
            await mark_public_event_changed_in_session(session, row.access_event_id)

    summary = movement_saga_summary(row)
    metadata = {"reason": detail}
    if event:
        event.raw_payload = {
            **(event.raw_payload or {}),
            "movement_saga": {
                **as_dict((event.raw_payload or {}).get("movement_saga")),
                **(summary or {}), "detail": detail, "historical_repair": True,
            },
        }
        metadata["movement_saga_id"] = str(row.id)
    receipt = movement_payload(row, include_history=True)
    await write_audit_log(
        session, category=TELEMETRY_CATEGORY_ACCESS,
        action="access_event.movement_reconciliation_requested" if event else "movement_saga.reconciliation_requested",
        actor=actor, actor_user_id=admin.id,
        target_entity="AccessEvent" if event else "MovementSaga", target_id=identity,
        target_label=event.registration_number if event else row.registration_number,
        diff={"old": before, "new": receipt}, metadata=metadata,
    )
    await session.commit()
    try:
        await event_bus.publish("movement_saga.reconciliation_requested", {
            "movement_saga": summary, "reason": detail, "requested_by": actor,
        })
    except Exception:
        logger.exception("movement_review_realtime_publish_failed")
    return receipt


def movement_payload(row: MovementSagaRecord, *, include_history: bool) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": str(row.id),
        "source": row.source,
        "state": row.state.value,
        "access_event_id": str(row.access_event_id) if row.access_event_id else None,
        "person_id": str(row.person_id) if row.person_id else None,
        "vehicle_id": str(row.vehicle_id) if row.vehicle_id else None,
        "registration_number": row.registration_number,
        "direction": row.direction.value if row.direction else None,
        "decision": row.decision.value if row.decision else None,
        "occurred_at": row.occurred_at.isoformat(),
        "gate_command_required": row.gate_command_required,
        "presence_committed": row.presence_committed,
        "reconciliation_required": row.reconciliation_required,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }
    if include_history:
        payload["failure_detail"] = row.failure_detail
        payload["idempotency_key"] = row.idempotency_key
        payload["gate_commands"] = [gate_command_payload(command) for command in row.gate_commands]
        payload["intent_payload"] = row.intent_payload
        payload["decision_payload"] = row.decision_payload
        payload["state_history"] = row.state_history
    return payload


def gate_command_payload(row: GateCommandRecord) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "idempotency_key": row.idempotency_key,
        "movement_saga_id": str(row.movement_saga_id) if row.movement_saga_id else None,
        "access_event_id": str(row.access_event_id) if row.access_event_id else None,
        "state": row.state.value,
        "action": row.action,
        "source": row.source,
        "gate_key": row.gate_key,
        "controller": row.controller,
        "reason": row.reason,
        "actor": row.actor,
        "registration_number": row.registration_number,
        "bypass_schedule": row.bypass_schedule,
        "leased_at": row.leased_at.isoformat() if row.leased_at else None,
        "lease_expires_at": row.lease_expires_at.isoformat() if row.lease_expires_at else None,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "completed_at": row.completed_at.isoformat() if row.completed_at else None,
        "accepted": row.accepted,
        "gate_state": row.gate_state,
        "detail": row.detail,
        "mechanically_confirmed": row.mechanically_confirmed,
        "requires_reconciliation": row.requires_reconciliation,
        "exception_class": row.exception_class,
        "metadata": row.command_metadata,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }
