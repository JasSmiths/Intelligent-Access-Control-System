from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.session import AsyncSessionLocal
from app.models import (
    AccessEvent,
    Anomaly,
    MovementSessionRecord,
    Person,
    Presence,
    Vehicle,
    VisitorPass,
)
from app.models.enums import (
    AccessDecision,
    AccessDirection,
    AnomalySeverity,
    AnomalyType,
    MovementSagaState,
    PresenceState,
    TimingClassification,
)
from app.modules.lpr.base import PlateRead
from app.services.access.authorization import (
    RecognitionAuthorizationDenied,
    recognition_deadline_for_event,
)
from app.services.access.completion_contracts import (
    ExternalCompletionOrigin,
    VisitorCompletionTarget,
)
from app.services.access.completion_database import access_session
from app.services.access.completion_results import reserve_information_in_session
from app.services.access.completion_store import (
    reserve_external_completion_in_session,
    reserve_window_completion_in_session,
)
from app.services.access.delivery import reserve_observation_outputs
from app.services.access.evidence import (
    AccessEvidence,
    AccessEvidenceResolver,
    external_schedule,
)
from app.services.access.hardware import (
    open_garage_doors_for_access_event,
    open_gate_for_access_event,
    publish_gate_open_skipped,
)
from app.services.access.payloads import (
    _access_event_raw_payload,
    _movement_intent_payload,
    _raw_payload_with_movement_saga,
)
from app.services.access.pipeline_contracts import WindowClaim
from app.services.access.pipeline_store import (
    assert_window_in_session,
    hold_window_in_session,
    terminalize_window_in_session,
)
from app.services.access.publication import reserve_initial_publication_in_session
from app.services.access.reads import (
    EXTERNAL_ADMISSION_DEPARTURE_REASON,
    EXTERNAL_ADMISSION_ORIGINAL_SUPERSEDED_REASON,
    EXTERNAL_ADMISSION_SOURCE_GATE_STATE_CHANGED,
    _external_admission_direction_resolution,
    _external_admission_from_read,
    _external_admission_payload,
    _external_gate_open_read,
    _gate_observation_from_gate_event,
    _movement_saga_idempotency_key,
    _webhook_trace_from_read,
)
from app.services.access.recovery_evidence_lane import (
    CollectedRecoveryEvidence,
    prepare_window_evidence,
)
from app.services.access.window_store import AccessWindowStore, StoredWindow
from app.services.attention import PLATE_ADMITTED, PLATE_DENIED
from app.services.ha_presence_reservations import reserve_all_in_session
from app.services.movement.admission import (
    AdmissionResult,
    AdmissionSessionInput,
    finalize_in_session,
)
from app.services.movement.sessions import (
    VEHICLE_SESSION_PAYLOAD_KEY,
    ExternalVehicleSessionMatch,
    MovementSessionService,
    coerce_gate_state,
    gate_observation_from_read,
)
from app.services.movement_ledger import MovementLedgerRepository
from app.services.settings import RuntimeConfig, get_runtime_config_for_session
from app.services.snapshots import alert_snapshot_metadata_from_event
from app.services.vehicle_information_jobs import eligible_arrival
from app.services.visitor_passes import VisitorPassReservationConflict, get_visitor_pass_service

logger = get_logger(__name__)


class AccessExecution:
    """Own core access transactions and dispatch through audited hardware owners."""

    def __init__(
        self,
        movement_ledger: MovementLedgerRepository,
        movement_sessions: MovementSessionService,
    ) -> None:
        self._movement_ledger = movement_ledger
        self._movement_sessions = movement_sessions

    async def execute(
        self,
        window: StoredWindow,
        *,
        claim: WindowClaim,
        read: PlateRead,
        direction_read: PlateRead,
        runtime: RuntimeConfig,
        trace: Any,
        finalize_started_at: datetime,
        webhook_trace: dict[str, Any],
        park_recovery: bool = False,
        collected: CollectedRecoveryEvidence | None = None,
    ) -> uuid.UUID | None:
        execution_started = time.monotonic()
        external_admission = _external_admission_from_read(read)
        async with access_session(AsyncSessionLocal) as session:
            if await self._reuse_window_in_session(session, claim, read):
                await session.commit()
                return None
        if collected is None:
            collected = CollectedRecoveryEvidence() if external_admission else await prepare_window_evidence(
                window, claim, read, direction_read, runtime, trace, park_recovery=park_recovery,
            )
        async with access_session(AsyncSessionLocal) as session:
            if await self._reuse_window_in_session(session, claim, read):
                await session.commit()
                return None
            runtime = await get_runtime_config_for_session(session)
            # Serialize owner journeys across concurrent plate reads and all owned vehicles.
            if getattr(runtime, "missed_exit_recovery_enabled", False):
                from app.services.resident_recovery import lock_owner

                candidate_owner = await session.scalar(
                    select(Vehicle.person_id).where(
                        Vehicle.registration_number == read.registration_number,
                        Vehicle.is_active.is_(True),
                    )
                )
                if candidate_owner:
                    await lock_owner(session, candidate_owner)
            evidence = await AccessEvidenceResolver(runtime).resolve(
                session,
                read,
                direction_read,
                external_admission,
                trace,
                camera_evidence=collected.camera,
                location_refresh=collected.location,
            )
            session_input = AdmissionSessionInput(
                (), window.summary.first_seen, window.summary.updated_at, read, runtime,
                evidence=window.summary.evidence,
            )
            span = trace.start_span(
                "Persist Access Event, Presence, and Anomalies",
                attributes={"decision": evidence.plan.decision.value, "direction": evidence.plan.direction.value},
            )
            admission = await self._persist_in_session(
                session, window, claim, session_input, evidence, external_admission,
                trace_id=trace.trace_id, finalize_started_at=finalize_started_at,
                webhook_trace=webhook_trace, execution_started=execution_started,
            )
            await session.commit()
        if admission is None:
            span.finish(output_payload={"reused": True})
            return None

        event, saga = admission.event, admission.saga
        span.finish(output_payload={"event_id": str(event.id), "gate_command_required": saga.gate_command_required,
                                    "presence_updated": admission.presence_changed})
        if external_admission and event.direction == AccessDirection.ENTRY:
            await publish_gate_open_skipped(event, evidence.direction_resolution, evidence.person)
        elif saga.gate_command_required and not external_admission:
            outcome = await open_gate_for_access_event(
                event, evidence.person, trace=trace, movement_saga_id=str(saga.id),
            )
            async with access_session(AsyncSessionLocal) as session:
                admission = await finalize_in_session(
                    session, saga_id=saga.id, gate_command_id=outcome.command_id, session_input=session_input,
                )
                await reserve_all_in_session(
                    session, [admission.ha_reservation] if admission.ha_reservation else []
                )
                await session.commit()
            # Garage work can neither block the primary admission commit nor
            # run during recovery of that commit. Recheck every target at dispatch.
            if (admission.admission_status == "verified" and outcome.admission_verified
                    and (outcome.metadata.get("automatic_entry_precondition") or {}).get("mode") == "fanout"):
                await open_garage_doors_for_access_event(event, evidence.person, outcome.intent.reason, trace=trace)
        return event.id

    async def _persist_in_session(
        self, session: AsyncSession, window: StoredWindow, claim: WindowClaim,
        session_input: AdmissionSessionInput, evidence: AccessEvidence,
        external_admission: dict[str, Any] | None, *, trace_id: str,
        finalize_started_at: datetime, webhook_trace: dict[str, Any], execution_started: float,
    ) -> AdmissionResult | None:
        """Reserve all consequences of one decision before any device I/O."""
        read, runtime = session_input.read, session_input.runtime
        vehicle, person = evidence.vehicle, evidence.person
        visitor_pass, visitor_pass_mode = evidence.visitor_pass, evidence.visitor_pass_mode
        direction_resolution = evidence.direction_resolution
        plan = evidence.plan
        allowed, direction, decision = plan.allowed, plan.direction, plan.decision
        # Captured gate state is direction evidence, not dispatch authority.
        # Every live authorized entry reaches the audited owner for fresh
        # designated-entry evidence; that owner may issue zero commands.
        gate_command_required = bool(
            allowed and direction == AccessDirection.ENTRY and not external_admission
        )
        movement_saga = await self._movement_ledger.create_movement_saga(
            session,
            idempotency_key=_movement_saga_idempotency_key(read),
            source=read.source,
            occurred_at=read.captured_at,
            registration_number=read.registration_number,
            person_id=person.id if person else None,
            vehicle_id=vehicle.id if vehicle else None,
            direction=direction,
            decision=decision,
            state=MovementSagaState.DIRECTION_RESOLVED,
            intent_payload=_movement_intent_payload(read, person, vehicle, allowed),
            decision_payload=direction_resolution,
        )
        # The uniqueness owner handles concurrent insertion. Lock/reload the returned
        # saga before attaching an event, including pre-existing incomplete rows.
        await session.refresh(movement_saga, with_for_update=True)
        if movement_saga.access_event_id:
            await terminalize_window_in_session(
                session, claim, event_id=movement_saga.access_event_id, saga_id=movement_saga.id
            )
            return None
        event = AccessEvent(
            vehicle=vehicle,
            person_id=person.id if person else None,
            registration_number=read.registration_number,
            direction=direction,
            decision=decision,
            confidence=read.confidence,
            source=read.source,
            occurred_at=read.captured_at,
            timing_classification=evidence.timing,
            raw_payload=_access_event_raw_payload(
                window=window,
                read=read,
                schedule_evaluation=evidence.schedule_evaluation,
                direction_resolution=direction_resolution,
                vehicle_visual_detection=None,
                visitor_pass=visitor_pass,
                visitor_pass_mode=visitor_pass_mode,
                external_admission=external_admission,
                trace_id=trace_id,
                finalize_started_at=finalize_started_at,
                webhook_trace=webhook_trace,
            ),
        )
        session.add(event)
        await session.flush()
        await self._movement_ledger.transition_movement_saga(
            session,
            movement_saga,
            MovementSagaState.PHYSICAL_COMMAND_PENDING
            if gate_command_required
            else MovementSagaState.COMPLETED,
            detail="access_event_persisted",
            access_event_id=event.id,
            publish_change=False,
            gate_command_required=gate_command_required,
            presence_committed=False,
            decision_payload=direction_resolution,
        )
        event.raw_payload = {
            **(event.raw_payload or {}),
            VEHICLE_SESSION_PAYLOAD_KEY: self._movement_sessions.initial_payload(
                (),
                evidence=window.summary.evidence,
                first_seen=window.summary.first_seen,
                updated_at=window.summary.updated_at,
                read=read,
                event=event,
            ),
        }

        await terminalize_window_in_session(
            session, claim, event_id=event.id, saga_id=movement_saga.id
        )

        if visitor_pass:
            visitor_service = get_visitor_pass_service()
            if visitor_pass_mode == "arrival":
                try:
                    await visitor_service.reserve_arrival_in_session(
                        session,
                        visitor_pass_id=visitor_pass.id,
                        event=event,
                        intent_id=uuid.uuid5(event.id, "automatic-gate-open"),
                        dispatch_deadline=await recognition_deadline_for_event(session, event),
                    )
                except (VisitorPassReservationConflict, RecognitionAuthorizationDenied) as exc:
                    # Preserve the observed event and refusal. Never consume a
                    # second pass or retry ingestion to hide this conflict.
                    event.decision, event.direction = AccessDecision.DENIED, AccessDirection.DENIED
                    movement_saga.decision, movement_saga.direction = event.decision, event.direction
                    movement_saga.gate_command_required = False
                    event.raw_payload = {
                        **(event.raw_payload or {}),
                        "visitor_reservation": {
                            "status": "denied",
                            "reason": str(exc),
                            "pass_id": str(visitor_pass.id),
                        },
                    }
            elif visitor_pass_mode == "departure":
                await visitor_service.record_departure(session, visitor_pass, event=event)
        if external_admission:
            await self._mark_external_admission_linked_session(
                session,
                external_admission,
                event_id=event.id,
                observed_at=read.captured_at,
            )

        anomalies = await self._build_anomalies(
            session,
            event,
            person,
            vehicle,
            event.decision == AccessDecision.GRANTED,
            visitor_pass=visitor_pass,
            external_admission=external_admission,
        )
        session.add_all(anomalies)

        if person and runtime.missed_exit_recovery_enabled:
            from app.services.resident_recovery import record_decision_in_session

            await record_decision_in_session(
                session, event=event, saga=movement_saga, person=person, config=runtime,
                recovery=direction_resolution.get("missed_exit_recovery"),
                elapsed_ms=round((time.monotonic() - execution_started) * 1000, 2),
            )
        admission = await finalize_in_session(
            session,
            saga_id=movement_saga.id,
            publish_change=False,
            mode="external" if external_admission else "live",
            historical_evidence=external_admission,
            session_input=session_input,
        )
        event = admission.event
        await reserve_observation_outputs(
            session,
            event=event,
            person=person,
            vehicle=vehicle,
            visitor_pass=visitor_pass,
            visitor_pass_mode=visitor_pass_mode,
            anomalies=anomalies,
        )

        await reserve_window_completion_in_session(
            session,
            event_id=event.id,
            window_id=window.summary.evidence.window_id,
            ingest_id=window.summary.best_ingest_id,
            visitor_target=VisitorCompletionTarget(
                visitor_pass.id, visitor_pass.vehicle_make, visitor_pass.vehicle_colour
            )
            if visitor_pass is not None and visitor_pass_mode == "arrival"
            else None,
            zone_mode=runtime.lpr_zone_filter_mode,
        )
        if eligible_arrival(
            event.direction, coerce_gate_state(gate_observation_from_read(read).get("state"))
        ):
            await reserve_information_in_session(
                session, event, origin_at=window.summary.min_received_at
            )
        await reserve_initial_publication_in_session(session, event.id)
        persisted_window = await assert_window_in_session(session, claim, completed=True)
        if visitor_pass_mode == "departure" and persisted_window.reason == "visitor_pass_departure_plate":
            await AccessWindowStore().activate_visitor_resolution_in_session(
                session, claim, max_seconds=runtime.lpr_debounce_max_seconds
            )
        await reserve_all_in_session(
            session, [admission.ha_reservation] if admission.ha_reservation else []
        )
        await assert_window_in_session(session, claim, completed=True)
        return admission

    async def _reuse_window_in_session(
        self,
        session: AsyncSession,
        claim: WindowClaim,
        read: PlateRead,
    ) -> bool:
        await assert_window_in_session(session, claim)
        existing = await self._movement_ledger.movement_saga_by_idempotency_key(
            session, _movement_saga_idempotency_key(read)
        )
        if existing is None:
            return False
        await session.refresh(existing, with_for_update=True)
        if (existing.source, existing.registration_number, existing.occurred_at) != (
            read.source,
            read.registration_number,
            read.captured_at,
        ):
            await hold_window_in_session(session, claim, reason="movement_identity_conflict")
        elif existing.access_event_id is None:
            # A retained orphan may have command evidence. Never reinterpret it
            # as a fresh access or replay hardware after a historical deletion.
            await hold_window_in_session(session, claim, reason="existing_movement_without_event")
        else:
            await terminalize_window_in_session(
                session, claim, event_id=existing.access_event_id, saga_id=existing.id
            )
        return True

    async def _build_anomalies(
        self,
        session: AsyncSession,
        event: AccessEvent,
        person: Person | None,
        vehicle: Vehicle | None,
        allowed: bool,
        *,
        visitor_pass: VisitorPass | None = None,
        external_admission: dict[str, Any] | None = None,
    ) -> list[Anomaly]:
        anomalies: list[Anomaly] = []

        if not vehicle:
            if visitor_pass:
                return anomalies
            external_mode = str((external_admission or {}).get("mode") or "").strip().lower()
            if external_mode == "departure":
                return anomalies
            anomaly = Anomaly(
                event=event,
                anomaly_type=AnomalyType.UNAUTHORIZED_PLATE,
                severity=AnomalySeverity.WARNING,
                message=(
                    PLATE_ADMITTED
                    if external_mode == "arrival"
                    else PLATE_DENIED
                ),
                context={
                    key: value
                    for key, value in {
                        "registration_number": event.registration_number,
                        "snapshot": alert_snapshot_metadata_from_event(event),
                        "external_admission": external_admission
                        if external_mode == "arrival"
                        else None,
                    }.items()
                    if value is not None
                },
            )
            anomalies.append(anomaly)
            return anomalies

        if not allowed:
            # A failed return-verification is not a failed schedule evaluation.
            if ((event.raw_payload or {}).get("schedule") or {}).get("allowed") is not False:
                return anomalies
            subject = person.display_name if person else event.registration_number
            anomalies.append(
                Anomaly(
                    event=event,
                    anomaly_type=AnomalyType.OUTSIDE_SCHEDULE,
                    severity=AnomalySeverity.WARNING,
                    message=f"{subject} was denied by schedule.",
                    context={
                        "person_id": str(person.id) if person else None,
                        "vehicle_id": str(vehicle.id),
                    },
                )
            )
            return anomalies

        if not person:
            return anomalies

        presence = await session.get(Presence, person.id)

        if (
            presence
            and event.direction == AccessDirection.ENTRY
            and presence.state == PresenceState.PRESENT
        ):
            anomalies.append(
                Anomaly(
                    event=event,
                    anomaly_type=AnomalyType.DUPLICATE_ENTRY,
                    severity=AnomalySeverity.WARNING,
                    message=f"{person.display_name} produced an entry while already present.",
                    context={"person_id": str(person.id)},
                )
            )
        if (
            presence
            and event.direction == AccessDirection.EXIT
            and presence.state == PresenceState.EXITED
        ):
            anomalies.append(
                Anomaly(
                    event=event,
                    anomaly_type=AnomalyType.DUPLICATE_EXIT,
                    severity=AnomalySeverity.INFO,
                    message=f"{person.display_name} produced an exit while already marked exited.",
                    context={"person_id": str(person.id)},
                )
            )
        return anomalies

    async def _mark_external_admission_linked_session(
        self,
        session: AsyncSession,
        external_admission: dict[str, Any],
        *,
        event_id: uuid.UUID,
        observed_at: datetime,
    ) -> None:
        mode = str(external_admission.get("mode") or "").strip().lower()
        if mode == "departure":
            session_id = external_admission.get(
                "external_admission_movement_session_id"
            ) or external_admission.get("linked_movement_session_id")
            reason = EXTERNAL_ADMISSION_DEPARTURE_REASON
        else:
            session_id = external_admission.get(
                "original_denied_movement_session_id"
            ) or external_admission.get("linked_movement_session_id")
            reason = EXTERNAL_ADMISSION_ORIGINAL_SUPERSEDED_REASON
        if not session_id:
            return
        try:
            row_id = uuid.UUID(str(session_id))
        except (TypeError, ValueError):
            return
        row = await session.get(MovementSessionRecord, row_id)
        if not row:
            return
        await self._movement_sessions.mark_external_session_superseded(
            session,
            row,
            reason=reason,
            matched_by=str(
                external_admission.get("matched_by")
                or external_admission.get("source")
                or "external_admission"
            ),
            evidence=external_admission.get("presence_evidence")
            if isinstance(external_admission.get("presence_evidence"), dict)
            else None,
            event_id=event_id,
            observed_at=observed_at,
        )

    async def persist_external_gate_open_admission(
        self,
        session: AsyncSession,
        match: ExternalVehicleSessionMatch,
        *,
        observed_at: datetime,
        gate_payload: dict[str, Any],
        runtime: RuntimeConfig,
    ) -> uuid.UUID | None:
        """Persist an observed external admission in the caller-owned transaction."""
        session_id = str(getattr(match.session, "id", "") or "")
        movement_saga = await self._movement_ledger.create_movement_saga(
            session,
            idempotency_key=f"movement:external-admission:arrival:{session_id}",
            source=EXTERNAL_ADMISSION_SOURCE_GATE_STATE_CHANGED,
            occurred_at=observed_at,
            registration_number=str(
                getattr(match.session, "registration_number", "")
                or match.access_event.registration_number
            ),
            direction=AccessDirection.ENTRY,
            decision=AccessDecision.GRANTED,
            state=MovementSagaState.DIRECTION_RESOLVED,
            intent_payload={
                "source": EXTERNAL_ADMISSION_SOURCE_GATE_STATE_CHANGED,
                "registration_number": str(
                    getattr(match.session, "registration_number", "")
                    or match.access_event.registration_number
                ),
                "captured_at": observed_at.isoformat(),
                "allowed": True,
                "person_id": None,
                "vehicle_id": None,
                "external_admission": {
                    "mode": "arrival",
                    "source": EXTERNAL_ADMISSION_SOURCE_GATE_STATE_CHANGED,
                    "original_denied_access_event_id": str(match.access_event.id),
                    "original_denied_movement_session_id": session_id,
                },
                "gate_observation": _gate_observation_from_gate_event(gate_payload, observed_at),
            },
        )
        await session.refresh(movement_saga, with_for_update=True)
        if movement_saga.access_event_id:
            return None

        external_admission = _external_admission_payload(
            match,
            mode="arrival",
            source=EXTERNAL_ADMISSION_SOURCE_GATE_STATE_CHANGED,
            observed_at=observed_at,
            gate_observation=_gate_observation_from_gate_event(gate_payload, observed_at),
            gate_payload=gate_payload,
        )
        read = _external_gate_open_read(
            match,
            observed_at=observed_at,
            gate_payload=gate_payload,
            external_admission=external_admission,
        )
        direction, direction_resolution = _external_admission_direction_resolution(
            read, external_admission
        )
        schedule_evaluation = external_schedule(external_admission)
        webhook_trace = _webhook_trace_from_read(read)
        event = AccessEvent(
            vehicle=None,
            person_id=None,
            registration_number=read.registration_number,
            direction=direction,
            decision=AccessDecision.GRANTED,
            confidence=read.confidence,
            source=EXTERNAL_ADMISSION_SOURCE_GATE_STATE_CHANGED,
            occurred_at=observed_at,
            timing_classification=TimingClassification.UNKNOWN,
            raw_payload=_access_event_raw_payload(
                window=None,
                read=read,
                schedule_evaluation=schedule_evaluation,
                direction_resolution=direction_resolution,
                vehicle_visual_detection=None,
                visitor_pass=None,
                visitor_pass_mode=None,
                external_admission=external_admission,
                trace_id=uuid.uuid4().hex,
                finalize_started_at=datetime.now(tz=UTC),
                webhook_trace=webhook_trace,
            ),
        )
        session.add(event)
        await session.flush()
        await self._movement_ledger.transition_movement_saga(
            session,
            movement_saga,
            MovementSagaState.COMPLETED,
            detail="external_gate_open_admission_recorded",
            access_event_id=event.id,
            publish_change=False,
            gate_command_required=False,
            presence_committed=False,
            decision_payload=direction_resolution,
        )
        event.raw_payload = {
            **(event.raw_payload or {}),
            VEHICLE_SESSION_PAYLOAD_KEY: self._movement_sessions.initial_payload(
                (read,),
                first_seen=observed_at,
                updated_at=observed_at,
                read=read,
                event=event,
            ),
        }
        admission = await finalize_in_session(
            session,
            saga_id=movement_saga.id,
            mode="external",
            publish_change=False,
            historical_evidence=external_admission,
            session_input=AdmissionSessionInput((read,), observed_at, observed_at, read, runtime),
        )
        await self._movement_sessions.mark_external_session_superseded(
            session,
            match.session,
            reason=EXTERNAL_ADMISSION_ORIGINAL_SUPERSEDED_REASON,
            matched_by=match.matched_by,
            evidence=match.evidence,
            event_id=event.id,
            observed_at=observed_at,
        )
        anomalies = await self._build_anomalies(
            session,
            event,
            None,
            None,
            True,
            external_admission=external_admission,
        )
        session.add_all(anomalies)
        await reserve_observation_outputs(
            session,
            event=event,
            person=None,
            vehicle=None,
            visitor_pass=None,
            visitor_pass_mode=None,
            anomalies=anomalies,
        )
        event.raw_payload = _raw_payload_with_movement_saga(
            event.raw_payload,
            state="completed",
            gate_command_required=False,
            presence_committed=False,
            movement_saga=movement_saga,
            detail="External gate opening recorded; no IACS hardware command was sent.",
        )
        await reserve_external_completion_in_session(
            session,
            event_id=event.id,
            origin=ExternalCompletionOrigin(
                uuid.uuid5(match.access_event.id, "external-gate-observation"), observed_at
            ),
            zone_mode=runtime.lpr_zone_filter_mode,
        )
        await reserve_information_in_session(session, event, origin_at=observed_at)
        await reserve_initial_publication_in_session(session, event.id)
        await reserve_all_in_session(
            session, [admission.ha_reservation] if admission.ha_reservation else []
        )
        return event.id
