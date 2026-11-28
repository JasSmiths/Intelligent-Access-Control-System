"""Finish pending resident encounters on committed, live near-gate phone updates."""
from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

from sqlalchemy.exc import SQLAlchemyError

from app.core.logging import get_logger
from app.modules.gate.base import GateState
from app.services.event_bus import RealtimeEvent, event_bus
from app.services.gate_commands import GateCommandIntent, get_gate_command_coordinator
from app.services.gate_controller import get_gate_controller
from app.services.movement.admission import AdmissionSessionInput, finalize_in_session
from app.services.resident_location_contracts import LOCATION_UPDATED
from app.services.resident_recovery import (
    RecoveryContended,
    apply_phone_arrival,
    discard_opened_arrival,
)

logger = get_logger(__name__)


async def complete_phone_arrival(context_id: uuid.UUID) -> None:
    """Sample the configured gate outside SQL, then recheck the original read under lock."""
    for delay in (0.0, 0.1, 0.3):
        if delay:
            await asyncio.sleep(delay)
        observed_at = datetime.now(UTC)
        try:
            async with asyncio.timeout(2):
                state = await get_gate_controller("configured").current_state()
            if state in {GateState.OPENING, GateState.OPEN, GateState.CLOSING}:
                await discard_opened_arrival(context_id)
                return
            if state != GateState.CLOSED:
                continue
            await apply_phone_arrival(context_id, closed_gate_observed_at=observed_at,
                gate_intent_factory=GateCommandIntent, execute_gate=get_gate_command_coordinator().execute_open,
                finalize_admission=finalize_in_session, admission_input_factory=AdmissionSessionInput)
            return
        except (RecoveryContended, TimeoutError):
            continue


class ResidentPhoneArrivals:
    """Coalesce local wakeups and keep provider I/O off the tracker listener."""

    def __init__(self) -> None:
        self._pending: dict[uuid.UUID, None] = {}
        self._wake = asyncio.Event()
        self._worker: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._worker is None:
            event_bus.subscribe(self._updated, scope="local", event_types=frozenset({LOCATION_UPDATED}))
            self._worker = asyncio.create_task(self._run(), name="resident-phone-arrivals")

    async def stop(self) -> None:
        event_bus.unsubscribe(self._updated)
        if self._worker is not None:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None
        self._pending.clear()

    async def _updated(self, event: RealtimeEvent) -> None:
        context_id = event.payload.get("pending_arrival")
        if isinstance(context_id, str):
            self._pending[uuid.UUID(context_id)] = None
            self._wake.set()

    async def _run(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            while self._pending:
                context_id = next(iter(self._pending))
                del self._pending[context_id]
                try:
                    await complete_phone_arrival(context_id)
                except (OSError, RuntimeError, ValueError, SQLAlchemyError) as exc:
                    logger.warning("resident_phone_arrival_failed", extra={"error_class": type(exc).__name__})
