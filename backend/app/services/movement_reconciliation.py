import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Literal

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.logging import get_logger
from app.db.session import AsyncSessionLocal
from app.models import GateCommandRecord, MovementSagaRecord
from app.models.enums import GateCommandState, MovementSagaState
from app.modules.gate.base import GateState
from app.services.access.completion_database import access_session
from app.services.access.delivery import recover_garage_outcome_outputs
from app.services.access_device_commands import (
    DEVICE_COMMAND_EVIDENCE_WINDOW_SECONDS,
    AccessDeviceCommandJournal,
    review_standalone_gate,
)
from app.services.actionable_notifications import get_actionable_notification_service
from app.services.attention import Problem, commit_with_alerts, report_problem
from app.services.durable_work import WorkReadiness, WorkTopic, work_wake
from app.services.event_bus import event_bus
from app.services.ha_presence_contracts import HaPresenceReservation
from app.services.ha_presence_reservations import reserve_all_in_session
from app.services.movement.admission import (
    finalize_in_session,
    recover_unattempted_visitor_reservations,
)
from app.services.movement_ledger import get_movement_ledger_repository, movement_saga_summary
from app.services.movement_work import movement_readiness
from app.services.notification_runs import NotificationRunStore
from app.services.resident_recovery import expire_pending_approvals
from app.services.telemetry import (
    TELEMETRY_CATEGORY_INTEGRATIONS,
    audit_log_event_payload,
    write_audit_log,
)

logger = get_logger(__name__)

RECONCILIATION_INTERVAL_SECONDS = 15.0
RECONCILIATION_GRACE_SECONDS = 20.0
SweepOwner = Literal["actionable", "garage", "approvals", "reservations", "sagas", "standalone"]
SWEEP_OWNERS: frozenset[SweepOwner] = frozenset({"actionable", "garage", "approvals", "reservations", "sagas", "standalone"})


class MovementReconciliationService:
    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._ledger = get_movement_ledger_repository()
        self._pending_events: list[tuple[str, dict]] = []
        self._wake = work_wake(WorkTopic.MOVEMENT)
        self._saga_cursor: uuid.UUID | None = None
        self._standalone_cursor: uuid.UUID | None = None
        self._reservation_cursor: uuid.UUID | None = None
        self._actionable_cursor: uuid.UUID | None = None
        self._next_pages: set[SweepOwner] = set()

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run(), name="movement-reconciliation")
        logger.info("movement_reconciliation_started")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        logger.info("movement_reconciliation_stopped")

    async def _run(self) -> None:
        while not self._stop_event.is_set():
            generation = self._wake.generation
            try:
                pending = await movement_readiness(lambda: AsyncSessionLocal())
                if not pending.ready:
                    await self._wake.wait(generation, pending, fallback_seconds=RECONCILIATION_INTERVAL_SECONDS)
                    continue
                while not self._stop_event.is_set():
                    await self.reconcile_once()
                    if not self._next_pages:
                        break
                    await asyncio.sleep(0)
                future = await movement_readiness(lambda: AsyncSessionLocal(), include_ready=False)
                await self._wake.wait(generation, future, fallback_seconds=RECONCILIATION_INTERVAL_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - Recovery remains bounded during failures.
                logger.warning("movement_reconciliation_failed", extra={"exception_class": type(exc).__name__})
                await self._wake.wait(generation, WorkReadiness(False, RECONCILIATION_INTERVAL_SECONDS),
                                      fallback_seconds=RECONCILIATION_INTERVAL_SECONDS)

    async def reconcile_once(self) -> int:
        self._pending_events = []
        # A failed scan retains its cursor for the next sweep. Only a successful
        # page can ask this sweep to run its owner again.
        owners = self._next_pages or SWEEP_OWNERS
        next_pages: set[SweepOwner] = set()
        actionable_outputs = 0
        if "actionable" in owners:
            try:
                actionable_outputs, self._actionable_cursor = (
                    await get_actionable_notification_service().reconcile_actionable_outputs(after_id=self._actionable_cursor)
                )
                if self._actionable_cursor is not None:
                    next_pages.add("actionable")
            except Exception as exc:  # noqa: BLE001 - independent recovery owners must still run.
                logger.error("actionable_output_reconciliation_failed", extra={"error_class": type(exc).__name__})
        garage_outputs = 0
        if "garage" in owners:
            garage_outputs = await recover_garage_outcome_outputs()
            if garage_outputs:
                next_pages.add("garage")
        recovered_reservations = 0
        if "reservations" in owners:
            recovered_reservations, self._reservation_cursor = await recover_unattempted_visitor_reservations(
                after_id=self._reservation_cursor
            )
            if self._reservation_cursor is not None:
                next_pages.add("reservations")
        now = datetime.now(tz=UTC)
        stale_cutoff = now - timedelta(seconds=RECONCILIATION_GRACE_SECONDS)
        command_saga_ids = (
            select(GateCommandRecord.movement_saga_id)
            .where(GateCommandRecord.movement_saga_id.is_not(None))
            .where(
                or_(
                    GateCommandRecord.requires_reconciliation.is_(True),
                    GateCommandRecord.state == GateCommandState.RECONCILIATION_REQUIRED,
                    and_(
                        GateCommandRecord.state == GateCommandState.LEASED,
                        GateCommandRecord.lease_expires_at.is_not(None),
                        GateCommandRecord.lease_expires_at <= now,
                    ),
                    and_(
                        GateCommandRecord.state == GateCommandState.ACCEPTED,
                        GateCommandRecord.mechanically_confirmed.is_(False),
                        GateCommandRecord.completed_at.is_not(None),
                        GateCommandRecord.completed_at <= stale_cutoff,
                    ),
                )
            )
        )
        async with access_session(AsyncSessionLocal) as session:
            rows = (
                await session.scalars(
                    select(MovementSagaRecord)
                    .options(
                        selectinload(MovementSagaRecord.access_event),
                        selectinload(MovementSagaRecord.gate_commands),
                    )
                    .where(
                        or_(
                            MovementSagaRecord.reconciliation_required.is_(True),
                            MovementSagaRecord.state == MovementSagaState.PHYSICAL_COMMAND_PENDING,
                            MovementSagaRecord.id.in_(command_saga_ids),
                        )
                    )
                    .where(MovementSagaRecord.id > self._saga_cursor if self._saga_cursor else True)
                    .order_by(MovementSagaRecord.id.asc())
                    .limit(25)
                )
            ).all() if "sagas" in owners else []
            next_saga_cursor = rows[-1].id if len(rows) == 25 else None
            count = actionable_outputs + garage_outputs + recovered_reservations
            if "approvals" in owners:
                expired = await expire_pending_approvals(session)
                if expired == 25:
                    next_pages.add("approvals")
                count += expired
            ha_reservations: list[HaPresenceReservation] = []
            for saga in rows:
                count += await self._reconcile_saga(
                    session,
                    saga,
                    ha_reservations=ha_reservations,
                )
            standalone_commands = (
                await session.scalars(
                    select(GateCommandRecord)
                    .where(GateCommandRecord.movement_saga_id.is_(None))
                    .where(
                        or_(
                            GateCommandRecord.requires_reconciliation.is_(True),
                            GateCommandRecord.state == GateCommandState.RECONCILIATION_REQUIRED,
                            and_(
                                GateCommandRecord.state == GateCommandState.LEASED,
                                GateCommandRecord.lease_expires_at.is_not(None),
                                GateCommandRecord.lease_expires_at <= now,
                            ),
                            and_(
                                GateCommandRecord.state == GateCommandState.ACCEPTED,
                                GateCommandRecord.mechanically_confirmed.is_(False),
                                GateCommandRecord.completed_at.is_not(None),
                                GateCommandRecord.completed_at <= stale_cutoff,
                            ),
                        )
                    )
                    .where(
                        GateCommandRecord.id > self._standalone_cursor
                        if self._standalone_cursor
                        else True
                    )
                    .order_by(GateCommandRecord.id.asc())
                    .limit(25)
                )
            ).all() if "standalone" in owners else []
            next_standalone_cursor = (
                standalone_commands[-1].id if len(standalone_commands) == 25 else None
            )
            for command in standalone_commands:
                count += await self._reconcile_standalone_gate_command(session, command)
            await reserve_all_in_session(session, ha_reservations)
            await commit_with_alerts(session)
            # Advance only after the batch commits; held rows keep their truthful state.
            self._saga_cursor = next_saga_cursor
            self._standalone_cursor = next_standalone_cursor
            if next_saga_cursor is not None:
                next_pages.add("sagas")
            if next_standalone_cursor is not None:
                next_pages.add("standalone")
            self._next_pages = next_pages
            publications, self._pending_events = self._pending_events, []
        for event_type, payload in publications:
            if event_type == "audit.log.created":
                try:
                    await event_bus.publish(event_type, payload)
                except Exception as exc:  # noqa: BLE001 - A refresh hint cannot undo a committed audit.
                    logger.warning("reconciliation_audit_hint_failed", extra={"error_class": type(exc).__name__})
            else:
                await event_bus.publish(event_type, payload)
        return count

    async def _reconcile_standalone_gate_command(self, session, command: GateCommandRecord) -> int:
        if isinstance(session, AsyncSession):
            await session.refresh(command, with_for_update=True)
        now = (
            await session.scalar(select(func.clock_timestamp()))
            if isinstance(session, AsyncSession)
            else datetime.now(tz=UTC)
        )
        if (
            command.state == GateCommandState.LEASED
            and command.lease_expires_at
            and command.lease_expires_at > now
        ):
            return 0
        if (command.command_metadata or {}).get("target_plan"):
            before = (
                command.command_metadata,
                command.state,
                command.completed_at,
                command.requires_reconciliation,
                command.lease_token,
                command.lease_expires_at,
            )
            await AccessDeviceCommandJournal().reconcile_parent_in_session(session, command)
            await review_standalone_gate(session, command, now)
            changed = before != (
                command.command_metadata,
                command.state,
                command.completed_at,
                command.requires_reconciliation,
                command.lease_token,
                command.lease_expires_at,
            )
            if changed:
                await self._audit_standalone_gate_command_reconciliation(
                    session,
                    command,
                    "Per-target command receipts reconciled.",
                    success=command.mechanically_confirmed,
                )
                if command.mechanically_confirmed:
                    await self._publish_standalone_command_reconciled(
                        command, GateState(command.gate_state or "unknown")
                    )
                elif not command.requires_reconciliation:
                    await self._publish_standalone_command_failed(
                        command, "Physical targets were not verified."
                    )
            return int(changed)
        if command.state == GateCommandState.LEASED:
            detail = "Standalone gate command lease expired without a target journal; delivery remains unknown."
            self._ledger.mark_gate_command_uncertain(command, at=now, detail=detail)
            await review_standalone_gate(session, command, now)
            await self._audit_standalone_gate_command_reconciliation(
                session, command, detail, success=False
            )
            return 1
        # Historical commands have no immutable physical target receipt. Neither
        # today's configured gate nor elapsed time can establish their outcome.
        return 0

    async def _reconcile_saga(
        self,
        session,
        saga: MovementSagaRecord,
        *,
        ha_reservations: list[HaPresenceReservation],
    ) -> int:
        now = (
            await session.scalar(select(func.clock_timestamp()))
            if isinstance(session, AsyncSession)
            else datetime.now(tz=UTC)
        )
        command = _latest_reconciliation_command(saga.gate_commands)
        if not command:
            pending_since = saga.updated_at or saga.created_at or saga.occurred_at
            if (
                saga.state == MovementSagaState.PHYSICAL_COMMAND_PENDING
                and pending_since
                and now - pending_since < timedelta(seconds=RECONCILIATION_GRACE_SECONDS)
            ):
                return 0
            if saga.access_event_id is not None:
                result = await finalize_in_session(session, saga_id=saga.id)
                if (result.admission_status == "pending" and not (result.admission_evidence or {}).get("gate_command_id")
                        and pending_since and now - pending_since > timedelta(seconds=DEVICE_COMMAND_EVIDENCE_WINDOW_SECONDS)):
                    await report_problem(session, Problem.GATE, saga.id,
                        "Entry was authorised but no gate receipt was recorded.",
                        event_id=saga.access_event_id, queue=NotificationRunStore())
                if result.ha_reservation is not None:
                    ha_reservations.append(result.ha_reservation)
                return int(result.changed)
            return 0
        if (
            command.state == GateCommandState.LEASED
            and command.lease_expires_at
            and command.lease_expires_at > now
        ):
            return 0
        if (command.command_metadata or {}).get("target_plan"):
            # The finalizer takes saga/event locks before any parent/target locks.
            # Reconciliation cannot bypass its admission or presence transition.
            result = await finalize_in_session(session, saga_id=saga.id, gate_command_id=command.id)
            if result.ha_reservation is not None:
                ha_reservations.append(result.ha_reservation)
            if not result.changed:
                return 0
            if result.admission_status == "verified":
                await self._publish_reconciled(
                    result.saga, command, GateState(command.gate_state or "unknown")
                )
            elif result.admission_status == "denied":
                detail = "The designated entry target was not verified."
                await self._publish_saga_failed(result.saga, detail)
            return 1
        if isinstance(session, AsyncSession):
            await session.refresh(saga, with_for_update=True)
            await session.refresh(command, with_for_update=True)
        if (
            command.state == GateCommandState.LEASED
            and command.lease_expires_at
            and command.lease_expires_at > now
        ):
            return 0
        if command.state == GateCommandState.LEASED:
            self._ledger.mark_gate_command_uncertain(
                command,
                at=now,
                detail="Gate command lease expired without a target journal; delivery remains unknown.",
            )
            await self._ledger.transition_movement_saga(
                session,
                saga,
                MovementSagaState.RECONCILIATION_REQUIRED,
                detail="Gate command lease expired before completion.",
                reconciliation_required=True,
            )
            await report_problem(session, Problem.GATE, command.id,
                "The gate command was interrupted. No outcome was confirmed.",
                event_id=saga.access_event_id, queue=NotificationRunStore())
            return 1
        return 0

    async def _publish_reconciled(
        self,
        saga: MovementSagaRecord,
        command: GateCommandRecord,
        state: GateState,
    ) -> None:
        payload = {
            "movement_saga": movement_saga_summary(saga),
            "gate_command_id": str(command.id),
            "gate_state": state.value,
        }
        self._pending_events.extend(
            [("movement_saga.reconciled", payload), ("gate.command.reconciled", payload)]
        )

    async def _publish_standalone_command_reconciled(
        self,
        command: GateCommandRecord,
        state: GateState,
    ) -> None:
        self._pending_events.append(
            (
                "gate.command.reconciled",
                {
                    "movement_saga": None,
                    "gate_command_id": str(command.id),
                    "gate_state": state.value,
                    "detail": command.detail,
                },
            )
        )

    async def _publish_saga_failed(self, saga: MovementSagaRecord, detail: str) -> None:
        self._pending_events.append(
            (
                "movement_saga.failed",
                {"movement_saga": movement_saga_summary(saga), "detail": detail},
            )
        )

    async def _publish_standalone_command_failed(
        self, command: GateCommandRecord, detail: str
    ) -> None:
        self._pending_events.append(
            (
                "gate.command.reconciliation_failed",
                {
                    "gate_command_id": str(command.id),
                    "gate_key": command.gate_key,
                    "detail": detail,
                },
            )
        )

    async def _audit_standalone_gate_command_reconciliation(
        self,
        session,
        command: GateCommandRecord,
        detail: str,
        *,
        success: bool,
    ) -> None:
        audit = await write_audit_log(
            session,
            category=TELEMETRY_CATEGORY_INTEGRATIONS,
            action="gate.command.reconciliation",
            actor="IACS_Reconciliation",
            target_entity="GateCommand",
            target_id=command.id,
            target_label=command.gate_key,
            outcome="success"
            if success
            else "requires_review"
            if command.requires_reconciliation
            else "failed",
            level="info" if success else "warning",
            metadata={
                "source": command.source,
                "gate_key": command.gate_key,
                "state": command.state.value,
                "accepted": command.accepted,
                "detail": detail,
            },
        )

        await session.flush()
        self._pending_events.append(("audit.log.created", audit_log_event_payload(audit)))


def _latest_reconciliation_command(commands: list[GateCommandRecord]) -> GateCommandRecord | None:
    candidates = [
        command
        for command in commands
        if command.requires_reconciliation
        or command.state in {GateCommandState.RECONCILIATION_REQUIRED, GateCommandState.LEASED}
        or (command.state == GateCommandState.ACCEPTED and not command.mechanically_confirmed)
    ]
    if not candidates:
        candidates = list(commands)
    return max(candidates, key=lambda command: command.updated_at, default=None)


@lru_cache
def get_movement_reconciliation_service() -> MovementReconciliationService:
    return MovementReconciliationService()
