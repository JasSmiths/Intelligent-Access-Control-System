from __future__ import annotations

import asyncio
import hashlib
import os
import re
import sys
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Self
from unittest.mock import patch
from urllib.parse import urlsplit

from pydantic import BaseModel, Field
from sqlalchemy import delete, or_, select, update
from sqlalchemy.orm import selectinload

from app.db.session import AsyncSessionLocal
from app.models import (
    AccessCompletionWork,
    AccessDeviceCommandRecord,
    AccessEvent,
    Anomaly,
    AuditLog,
    AutomationRun,
    GateCommandRecord,
    GateStateObservation,
    HaPresenceEffect,
    LprDebounceWindow,
    LprIngestEvent,
    LprObservationToken,
    LprWindowMember,
    MovementSagaRecord,
    MovementSessionObservation,
    MovementSessionRecord,
    NotificationRun,
    Person,
    Presence,
    Schedule,
    TelemetrySpan,
    TelemetryTrace,
    Vehicle,
    VehicleInformationJob,
    VehiclePersonAssignment,
)
from app.models.enums import (
    AccessDecision,
    AccessDirection,
    AnomalyType,
    GateCommandState,
    PresenceState,
)
from app.modules.gate.base import GateState
from app.modules.lpr.base import PlateRead
from app.services.access import evidence as access_evidence_module
from app.services.access import execution as access_execution_module
from app.services.access import hardware as access_hardware_module
from app.services.access.pipeline_contracts import TrustedGateObservation, WindowClaim
from app.services.access.publication import AccessPublicationStore
from app.services.access.publication_worker import AccessPublicationLane
from app.services.access.reads import (
    GATE_OBSERVATION_PAYLOAD_KEY,
    PRESERVE_GATE_OBSERVATION_PAYLOAD_KEY,
)
from app.services.access_device_commands import (
    AccessDeviceCommandJournal,
    target_idempotency_key,
)
from app.services.access_events import AccessEventService
from app.services.event_bus import event_bus
from app.services.gate_commands import GateCommandIntent, GateCommandOutcome
from app.services.ha_presence_reservations import invalidate_people_in_session
from app.services.realtime_contracts import RealtimePublishReceipt
from app.services.settings import get_runtime_config
from app.services.telemetry import telemetry

SIMULATION_SOURCE = "simulation_e2e"
SCENARIO_IDS = (
    "known_arrival_closed_gate",
    "known_exit_open_gate",
    "rapid_same_vehicle_reads",
    "multiple_arrivals_under_two_minutes",
    "open_gate_convoy_arrivals",
    "multiple_exits_same_gate_open",
    "unknown_plate_denied",
)

_RUN_LOCK = asyncio.Lock()
_FULL_ACCESS_FLOW_CAPABILITY_SEAL = object()


class FullAccessFlowIsolationError(RuntimeError):
    """The full access-flow runner is restricted to the isolated validation harness."""


@dataclass(frozen=True)
class FullAccessFlowIsolationCapability:
    """A simulator-only capability issued after the harness isolation checks."""

    _seal: object


@dataclass(frozen=True)
class _FullAccessFlowIsolationSnapshot:
    platform: str
    network_interfaces: frozenset[str]
    docker_socket_present: bool
    runtime_credential_source_present: bool
    environment: Mapping[str, str]


def issue_isolated_full_access_flow_capability() -> FullAccessFlowIsolationCapability:
    """Issue the simulator-only capability after proving the validation boundary."""
    _assert_full_access_flow_isolation()
    return FullAccessFlowIsolationCapability(_FULL_ACCESS_FLOW_CAPABILITY_SEAL)


def _require_isolated_full_access_flow_capability(
    capability: FullAccessFlowIsolationCapability | None,
) -> None:
    if (
        not isinstance(capability, FullAccessFlowIsolationCapability)
        or capability._seal is not _FULL_ACCESS_FLOW_CAPABILITY_SEAL
    ):
        raise FullAccessFlowIsolationError(
            "Full access-flow simulation requires an isolated validation capability."
        )
    _assert_full_access_flow_isolation()


def _assert_full_access_flow_isolation() -> None:
    error = _full_access_flow_isolation_error(_full_access_flow_isolation_snapshot())
    if error:
        raise FullAccessFlowIsolationError(error)


def _full_access_flow_isolation_snapshot() -> _FullAccessFlowIsolationSnapshot:
    interfaces = Path("/sys/class/net")
    try:
        network_interfaces = (
            frozenset(path.name for path in interfaces.iterdir())
            if interfaces.is_dir()
            else frozenset()
        )
    except OSError:
        network_interfaces = frozenset()
    workspace = Path("/workspace")
    runtime_paths = (
        workspace / ".env",
        workspace / "backend/.env",
        workspace / "data",
        workspace / "logs",
        Path.cwd() / ".env",
    )
    return _FullAccessFlowIsolationSnapshot(
        platform=sys.platform,
        network_interfaces=network_interfaces,
        docker_socket_present=any(
            path.exists() or path.is_symlink()
            for path in (Path("/var/run/docker.sock"), Path("/run/docker.sock"))
        ),
        runtime_credential_source_present=any(path.exists() or path.is_symlink() for path in runtime_paths),
        environment={key: value for key, value in os.environ.items() if key.startswith("IACS_")},
    )


def _full_access_flow_isolation_error(snapshot: _FullAccessFlowIsolationSnapshot) -> str | None:
    """Mirror the validation proof without importing its test or harness code."""
    if snapshot.platform != "linux" or snapshot.network_interfaces != frozenset({"lo"}):
        return "Full access-flow simulation requires a loopback-only Linux namespace."
    if snapshot.docker_socket_present:
        return "Full access-flow simulation refuses a Docker socket."
    if snapshot.runtime_credential_source_present:
        return "Full access-flow simulation refuses workspace runtime credential sources."

    environment = snapshot.environment
    required = {
        "IACS_ENVIRONMENT": "testing",
        "IACS_VALIDATION_MODE": "persistence",
        "IACS_RECOVERY_PROBES": "synthetic-only",
        "IACS_AUTO_CREATE_SCHEMA": "false",
        "IACS_SEED_DEMO_DATA": "false",
        "IACS_AUTH_SECRET_KEY": "validation-synthetic-auth-root-never-production",
        "IACS_DATA_DIR": "/isolated/runtime",
        "IACS_LOG_DIR": "/isolated/logs",
        "IACS_WORKSPACE_DIR": "/workspace",
    }
    if any(environment.get(key) != value for key, value in required.items()):
        return "Full access-flow simulation requires the explicit validation testing namespace."
    if any(
        value
        for key, value in environment.items()
        if key != "IACS_AUTH_SECRET_KEY"
        and any(fragment in key for fragment in ("TOKEN", "PASSWORD", "API_KEY"))
    ):
        return "Full access-flow simulation refuses integration credential environment."
    try:
        database = urlsplit(environment.get("IACS_DATABASE_URL", ""))
        redis = urlsplit(environment.get("IACS_REDIS_URL", ""))
        database_valid = (
            database.scheme == "postgresql+asyncpg"
            and database.hostname == "127.0.0.1"
            and database.port == 5432
            and database.username == "validation"
            and database.password == "synthetic-validation-only"
            and bool(re.fullmatch(r"/iacs_validation_[a-z0-9_]+", database.path))
            and not database.query
            and not database.fragment
        )
        redis_valid = (
            redis.scheme == "redis"
            and redis.hostname == "127.0.0.1"
            and redis.port == 6379
            and redis.username is None
            and redis.password is None
            and not redis.query
            and not redis.fragment
        )
    except ValueError:
        database_valid = redis_valid = False
    if not database_valid or not redis_valid:
        return "Full access-flow simulation requires the isolated loopback PostgreSQL and Redis namespace."
    return None


class FullAccessFlowRequest(BaseModel):
    cleanup: bool = True
    start_at: datetime | None = None
    scenario_ids: list[str] | None = Field(default=None, min_length=1)
    include_debug: bool = False
    confirmation_token: str | None = Field(default=None, max_length=160)


class SimulationIssue(BaseModel):
    code: str
    severity: Literal["info", "warning", "critical"]
    scenario_id: str
    step_id: str
    expected: Any = None
    observed: Any = None
    recommended_fix: str


class SimulationScenarioResult(BaseModel):
    scenario_id: str
    status: Literal["passed", "failed"]
    steps: int
    access_event_ids: list[str]
    suppressed_reads: int
    anomalies: int
    gate_actions: int
    notification_intents: int
    evidence: dict[str, Any]
    issue_codes: list[str]
    debug: dict[str, Any] | None = None


class SimulationSummary(BaseModel):
    scenarios: int
    steps: int
    access_events: int
    suppressed_reads: int
    anomalies: int
    simulated_gate_actions: int
    notification_intents: int
    issues: int


class FullAccessFlowReport(BaseModel):
    run_id: str
    status: Literal["passed", "failed"]
    started_at: datetime
    finished_at: datetime
    summary: SimulationSummary
    issues: list[SimulationIssue]
    scenarios: list[SimulationScenarioResult]


@dataclass(frozen=True)
class SyntheticVehiclePerson:
    key: str
    person_id: uuid.UUID
    vehicle_id: uuid.UUID
    registration_number: str
    display_name: str


@dataclass(frozen=True)
class SyntheticDataSet:
    marker: str
    schedule_id: uuid.UUID
    people: dict[str, SyntheticVehiclePerson]


@dataclass
class SimulationRecorder:
    realtime_events: list[dict[str, Any]] = field(default_factory=list)
    gate_actions: list[dict[str, Any]] = field(default_factory=list)
    garage_actions: list[dict[str, Any]] = field(default_factory=list)
    notification_intents: list[dict[str, Any]] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        return {
            "realtime_events": len(self.realtime_events),
            "gate_actions": len(self.gate_actions),
            "garage_actions": len(self.garage_actions),
            "notification_intents": len(self.notification_intents),
            "suppressed_reads": sum(1 for event in self.realtime_events if event["type"] == "plate_read.suppressed"),
        }


class HardwareFreeAccessEventService(AccessEventService):
    def __init__(self, recorder: SimulationRecorder) -> None:
        super().__init__()
        self._recorder = recorder

    async def drive_read(self, read: PlateRead, *, flush: bool) -> None:
        """Drive the actual SQL intake, without starting background/provider owners."""
        observation = read.raw_payload[GATE_OBSERVATION_PAYLOAD_KEY]
        await self.enqueue_plate_read(read, observation=TrustedGateObservation(
            GateState(observation["state"]), read.captured_at, controller="simulation"))
        self._runtime = await get_runtime_config()
        coordinator = await self._pipeline.acquire_coordinator()
        if coordinator is None:
            raise FullAccessFlowIsolationError("Synthetic intake requires exclusive coordinator ownership.")
        try:
            ingest = await self._pipeline.claim_next_read(coordinator)
            if ingest is not None:
                immediate = await self._handle_queued_read(ingest)
                if immediate is not None:
                    await self._finalize_window(immediate)
            while window := await self._pipeline.next_flush_window(
                coordinator, quiet_seconds=0 if flush else self._runtime.lpr_debounce_quiet_seconds,
                # This explicit inert-fixture flush also handles its synthetic
                # future timestamps; production always uses configured clocks.
                max_seconds=float("-inf") if flush else self._runtime.lpr_debounce_max_seconds,
            ):
                await self._finalize_window(window)
        finally:
            await self._pipeline.release_coordinator(coordinator)

    async def flush(self) -> None:
        coordinator = await self._pipeline.acquire_coordinator()
        if coordinator is None:
            raise FullAccessFlowIsolationError("Synthetic flush requires exclusive coordinator ownership.")
        try:
            while window := await self._pipeline.next_flush_window(
                coordinator, quiet_seconds=0, max_seconds=float("-inf"),
            ):
                await self._finalize_window(window)
        finally:
            await self._pipeline.release_coordinator(coordinator)

    async def _finalize_window(self, claim: WindowClaim) -> None:
        # This finite runner owns no background evidence lane. Its instrumented
        # execution completes in this call before the fixture records the event.
        await self._execute_frozen_window(claim, park_recovery=False)
        async with AsyncSessionLocal() as session:
            window = await session.get(LprDebounceWindow, claim.window_id)
            if window is None or window.access_event_id is None:
                return
            event = await session.get(AccessEvent, window.access_event_id)
            ingest = await session.get(LprIngestEvent, window.best_ingest_id)
            if event is None or ingest is None:
                raise RuntimeError("Synthetic committed evidence is missing.")
            # Fixture metadata is not copied by production's compact projection.
            simulation = ingest.normalized_payload.get("raw_payload", {}).get("simulation", {})
            event.raw_payload = {**event.raw_payload, "simulation": simulation}
            await session.execute(update(AccessCompletionWork).where(
                AccessCompletionWork.event_id == event.id,
                AccessCompletionWork.stage != "publication",
            ).values(state="skipped", outcome="hardware_free_simulation",
                     lease_token=None, lease_until=None, completed_at=datetime.now(UTC)))
            await session.execute(update(VehicleInformationJob).where(
                VehicleInformationJob.event_id == event.id,
            ).values(status="skipped", outcome="hardware_free_simulation",
                     lease_token=None, lease_until=None, completed_at=datetime.now(UTC)))
            anomaly_ids = list(await session.scalars(select(Anomaly.id).where(Anomaly.event_id == event.id)))
            notice_ids = [uuid.uuid5(event.id, "access.authorized_entry.notification")] + [
                uuid.uuid5(identity, "access.anomaly.notification") for identity in anomaly_ids]
            notices = list(await session.scalars(select(NotificationRun).where(NotificationRun.id.in_(notice_ids))))
            for notice in notices:
                self._recorder.notification_intents.append(dict(notice.context))
                notice.status, notice.finished_at = "skipped", datetime.now(UTC)
                notice.skipped_reasons = ["hardware_free_simulation"]
            # Required workflow reservations still exist, but inert replay never
            # leaves a queued action that could execute after fixture restoration.
            await session.execute(update(AutomationRun).where(
                AutomationRun.source == "access_event",
                AutomationRun.trigger_payload["id"].astext == str(event.id),
            ).values(status="skipped", finished_at=datetime.now(UTC),
                     review_reason="hardware_free_simulation", claim_token=None, lease_expires_at=None))
            await session.commit()
        # Exercise the real durable publication checkpoint with the injected
        # recording transport; no detached optional owner is started.
        store = AccessPublicationStore()
        lane = AccessPublicationLane(store, event_bus)
        while publication := await store.claim():
            await lane.deliver(publication)


class HardwareFreeEvidence(access_evidence_module.AccessEvidenceResolver):
    async def _resolve_duplicate_arrival_with_camera(
        self,
        read: PlateRead,
        person: Person,
        *,
        trace: Any | None = None,
    ) -> dict[str, Any]:
        return {
            "camera": "simulation",
            "provider": "simulation",
            "direction": "unknown",
            "confidence": 0.0,
            "reason": "Hardware-free simulation does not call camera vision.",
        }



async def _persist_synthetic_verified_gate_receipt(
    event: AccessEvent,
    *,
    movement_saga_id: str | None,
    reason: str,
) -> tuple[str, dict[str, Any], GateCommandIntent]:
    """Write simulator provenance through the real receipt/admission schema only."""
    target_device_id = uuid.uuid5(event.id, "simulation-e2e-entry-gate")
    target_key = "simulation-e2e-entry-gate"
    intent_id = str(uuid.uuid5(event.id, "simulation-e2e-gate-open"))
    operation_key = f"simulation-gate:open:event:{event.id}"
    binding_snapshot = {
        "providers": [
            {
                "provider": "simulation",
                "external_id": target_key,
                "config_fingerprint": hashlib.sha256(b"simulation-e2e-provider").hexdigest(),
            }
        ],
        "schedule_id": None,
        "enabled": True,
        "open_for_access": True,
    }
    binding_fingerprint = hashlib.sha256(
        f"simulation-e2e:{event.id}:{target_device_id}".encode()
    ).hexdigest()
    target = {
        "target_device_id": str(target_device_id),
        "device_key": target_key,
        "kind": "gate",
        "binding_snapshot": binding_snapshot,
        "binding_fingerprint": binding_fingerprint,
    }
    target_plan = {
        "version": 1,
        "action": "open",
        "target_device_key": target_key,
        "require_admission": True,
        "gate_only": True,
        "automatic_entry_policy": True,
        "admission_device_key": target_key,
        "admission_target_device_id": str(target_device_id),
        "targets": [target],
    }
    saga_id = uuid.UUID(movement_saga_id) if movement_saga_id else None
    started_at = datetime.now(tz=UTC)
    intent = GateCommandIntent(
        reason=reason,
        source=SIMULATION_SOURCE,
        controller_name="simulation",
        event_id=str(event.id),
        movement_saga_id=str(saga_id) if saga_id else None,
        registration_number=event.registration_number,
        actor="Simulation",
        idempotency_key=operation_key,
        intent_id=intent_id,
        target_device_key=target_key,
        target_plan=target_plan,
        require_admission=True,
        automatic_entry_policy=True,
        metadata={"simulation": {"synthetic_receipt": True}},
    )
    async with AsyncSessionLocal() as session:
        parent = GateCommandRecord(
            idempotency_key=operation_key,
            movement_saga_id=saga_id,
            access_event_id=event.id,
            state=GateCommandState.ACCEPTED,
            action="open",
            source=SIMULATION_SOURCE,
            gate_key="simulation",
            controller="simulation",
            reason=reason,
            actor="Simulation",
            registration_number=event.registration_number,
            started_at=started_at,
            completed_at=started_at,
            accepted=True,
            gate_state=GateState.OPENING.value,
            detail=reason,
            command_metadata={
                "recovery_version": 2,
                "intent_id": intent_id,
                "target_plan": target_plan,
                "delivery": "accepted",
                "automatic_entry_precondition": {"mode": "fanout", "synthetic": True},
                "simulation": {"synthetic_receipt": True},
            },
        )
        session.add(parent)
        await session.flush()
        target_command = AccessDeviceCommandRecord(
            gate_command_id=parent.id,
            target_device_id=target_device_id,
            device_key=target_key,
            action="open",
            intent_id=intent_id,
            idempotency_key=target_idempotency_key(operation_key, str(target_device_id), "open"),
            recovery_version=1,
            state="accepted",
            binding_snapshot=binding_snapshot,
            binding_fingerprint=binding_fingerprint,
            attempted_at=started_at,
            completed_at=started_at,
            accepted=True,
            gate_state=GateState.OPENING.value,
            provider_receipts=[
                {
                    "provider": "simulation",
                    "external_id": target_key,
                    "delivery": "accepted",
                    "status": "accepted",
                    "attempted_at": started_at.isoformat(),
                    "completed_at": started_at.isoformat(),
                    "state": GateState.OPENING.value,
                    "acceptance_basis": "synthetic_simulation",
                }
            ],
            detail=reason,
        )
        session.add(target_command)
        await session.flush()
        await AccessDeviceCommandJournal._verify(
            session,
            target_command,
            {
                "provider": "simulation",
                "state": GateState.OPENING.value,
                "observed_at": started_at,
            },
            started_at,
        )
        projection = await AccessDeviceCommandJournal().reconcile_parent_in_session(session, parent)
        if not projection or not projection["admission_verified"]:
            raise RuntimeError("Synthetic gate receipt did not retain verified admission evidence.")
        command_id = str(parent.id)
        await session.commit()
    return command_id, projection, intent


class HardwareFreePatchScope:
    def __init__(self, recorder: SimulationRecorder) -> None:
        self._recorder = recorder
        self._had_publish_attr = "publish" in event_bus.__dict__
        self._original_publish_attr = event_bus.__dict__.get("publish")
        self._evidence_patch = patch.object(access_execution_module, "AccessEvidenceResolver", HardwareFreeEvidence)
        self._original_gate_open = access_execution_module.open_gate_for_access_event
        self._original_garages = access_execution_module.open_garage_doors_for_access_event
        self._original_gate_skip = access_execution_module.publish_gate_open_skipped

    async def __aenter__(self) -> Self:
        async def capture_publish(event_type: str, payload: dict[str, Any]) -> RealtimePublishReceipt:
            if event_type == "plate_read.suppressed" and payload.get("ingest_event_id"):
                async with AsyncSessionLocal() as session:
                    ingest = await session.get(LprIngestEvent, uuid.UUID(payload["ingest_event_id"]))
                    simulation = (ingest.normalized_payload.get("raw_payload", {}).get("simulation", {})
                                  if ingest is not None else {})
                payload = {**payload, **simulation}
            self._recorder.realtime_events.append(
                {
                    "type": event_type,
                    "payload": payload,
                    "created_at": datetime.now(tz=UTC).isoformat(),
                }
            )
            return RealtimePublishReceipt("in_process", True)

        async def capture_gate_open(
            event: AccessEvent,
            person: Person | None,
            *,
            trace: Any | None = None,
            movement_saga_id: str | None = None,
        ) -> GateCommandOutcome:
            started_at = datetime.now(tz=UTC)
            reason = (
                f"Simulated automatic LPR grant for {event.registration_number}"
                f"{f' ({person.display_name})' if person else ''}"
            )
            command_id, projection, intent = await _persist_synthetic_verified_gate_receipt(
                event,
                movement_saga_id=movement_saga_id,
                reason=reason,
            )
            action = {
                "action": "gate.open",
                "event_id": str(event.id),
                "registration_number": event.registration_number,
                "accepted": True,
                "state": GateState.OPENING.value,
                "detail": reason,
                "command_id": command_id,
                "target_command_id": projection["target_receipts"][0]["command_id"],
                "admission_verified": True,
                "synthetic": True,
            }
            self._recorder.gate_actions.append(action)
            await access_hardware_module.audit_automatic_hardware_command(
                action="gate.open.automatic",
                event=event,
                person=person,
                target_entity="Gate",
                target_label="Simulated Gate",
                outcome="accepted",
                level="info",
                metadata={
                    "controller": "simulation",
                    "reason": reason,
                    "accepted": True,
                    "state": GateState.OPENING.value,
                    "detail": reason,
                },
            )
            await event_bus.publish("gate.open_requested", action)
            return GateCommandOutcome(
                intent=intent,
                accepted=projection["accepted"],
                state=GateState(projection["state"]),
                detail=reason,
                started_at=started_at,
                completed_at=datetime.now(tz=UTC),
                mechanically_confirmed=projection["mechanically_confirmed"],
                admission_verified=projection["admission_verified"],
                target_receipts=projection["target_receipts"],
                command_id=command_id,
                reconciliation_required=projection["requires_reconciliation"],
                metadata={
                    **projection,
                    "automatic_entry_precondition": {"mode": "fanout", "synthetic": True},
                    "simulation": {"synthetic_receipt": True},
                },
            )

        async def capture_garages(
            event: AccessEvent, person: Person | None, reason: str, *, trace: Any | None = None,
        ) -> None:
            if person and person.garage_door_entity_ids:
                self._recorder.garage_actions.append(
                    {
                        "action": "garage_door.open",
                        "event_id": str(event.id),
                        "registration_number": event.registration_number,
                        "entity_ids": list(person.garage_door_entity_ids),
                        "detail": reason,
                    }
                )

        async def capture_gate_skip(
            event: AccessEvent,
            direction_resolution: dict[str, Any],
            person: Person | None = None,
        ) -> None:
            self._recorder.gate_actions.append(
                {
                    "action": "gate.open",
                    "event_id": str(event.id),
                    "registration_number": event.registration_number,
                    "accepted": False,
                    "state": (direction_resolution.get("gate_observation") or {}).get("state")
                    or GateState.UNKNOWN.value,
                    "detail": "Skipped because the simulated gate was not closed at plate-read time.",
                }
            )
            await access_hardware_module.publish_gate_open_skipped(event, direction_resolution, person)

        self._evidence_patch.start()
        event_bus.publish = capture_publish  # type: ignore[method-assign]
        access_execution_module.open_gate_for_access_event = capture_gate_open
        access_execution_module.open_garage_doors_for_access_event = capture_garages
        access_execution_module.publish_gate_open_skipped = capture_gate_skip
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        self._evidence_patch.stop()
        access_execution_module.publish_gate_open_skipped = self._original_gate_skip
        access_execution_module.open_gate_for_access_event = self._original_gate_open
        access_execution_module.open_garage_doors_for_access_event = self._original_garages
        if self._had_publish_attr:
            event_bus.publish = self._original_publish_attr  # type: ignore[assignment,method-assign]
        else:
            delattr(event_bus, "publish")


@dataclass
class SimulationRunContext:
    run_id: str
    marker: str
    start_at: datetime
    include_debug: bool
    data: SyntheticDataSet
    service: HardwareFreeAccessEventService
    recorder: SimulationRecorder
    issues: list[SimulationIssue] = field(default_factory=list)
    steps_run: int = 0

    async def reset_scenario(self, presence_states: dict[str, PresenceState]) -> None:
        await self.service.flush()
        async with AsyncSessionLocal() as session:
            for person in self.data.people.values():
                state = presence_states.get(person.key, PresenceState.EXITED)
                presence = await session.get(Presence, person.person_id)
                if not presence:
                    presence = Presence(person_id=person.person_id)
                    session.add(presence)
                presence.state = state
                presence.last_event_id = None
                presence.last_changed_at = self.start_at - timedelta(minutes=1)
            await invalidate_people_in_session(session, [p.person_id for p in self.data.people.values()],
                                              reason="simulation_reset")
            await session.commit()

    async def inject_read(
        self,
        scenario_id: str,
        step_id: str,
        registration_number: str,
        *,
        offset_seconds: int,
        gate_state: str,
        confidence: float = 0.98,
        flush: bool = True,
    ) -> None:
        self.steps_run += 1
        captured_at = self.start_at + timedelta(seconds=offset_seconds)
        raw_payload = {
            "simulation": {
                "run_id": self.run_id,
                "marker": self.marker,
                "scenario_id": scenario_id,
                "step_id": step_id,
            },
            PRESERVE_GATE_OBSERVATION_PAYLOAD_KEY: True,
            GATE_OBSERVATION_PAYLOAD_KEY: {
                "state": gate_state,
                "observed_at": captured_at.isoformat(),
                "controller": "simulation",
                "entity_id": "cover.simulated_top_gate",
            },
            "alarm": {
                "eventPath": f"/protect/events/event/{self.run_id}-{scenario_id}-{step_id}",
                "triggers": [
                    {
                        "eventId": f"{self.run_id}-{scenario_id}-{step_id}",
                        "device": "simulation-camera",
                    }
                ],
            },
        }
        await self.service.drive_read(
            PlateRead(
                registration_number=registration_number,
                confidence=confidence,
                source=SIMULATION_SOURCE,
                captured_at=captured_at,
                raw_payload=raw_payload,
            ),
            flush=flush,
        )

    async def flush(self) -> None:
        await self.service.flush()

    async def events_for_scenario(self, scenario_id: str) -> list[AccessEvent]:
        async with AsyncSessionLocal() as session:
            rows = (
                await session.scalars(
                    select(AccessEvent)
                    .options(selectinload(AccessEvent.anomalies))
                    .where(AccessEvent.source == SIMULATION_SOURCE)
                    .order_by(AccessEvent.occurred_at.asc(), AccessEvent.id.asc())
                )
            ).all()
        return [
            event
            for event in rows
            if _event_simulation_payload(event).get("run_id") == self.run_id
            and _event_simulation_payload(event).get("scenario_id") == scenario_id
        ]

    async def all_events(self) -> list[AccessEvent]:
        async with AsyncSessionLocal() as session:
            rows = (
                await session.scalars(
                    select(AccessEvent)
                    .options(selectinload(AccessEvent.anomalies))
                    .where(AccessEvent.source == SIMULATION_SOURCE)
                    .order_by(AccessEvent.occurred_at.asc(), AccessEvent.id.asc())
                )
            ).all()
        return [event for event in rows if _event_simulation_payload(event).get("run_id") == self.run_id]

    async def presence_for(self, person_key: str) -> PresenceState | None:
        person = self.data.people[person_key]
        async with AsyncSessionLocal() as session:
            presence = await session.get(Presence, person.person_id)
        return presence.state if presence else None

    def add_issue(
        self,
        code: str,
        *,
        severity: Literal["info", "warning", "critical"] = "warning",
        scenario_id: str,
        step_id: str,
        expected: Any,
        observed: Any,
    ) -> None:
        self.issues.append(
            SimulationIssue(
                code=code,
                severity=severity,
                scenario_id=scenario_id,
                step_id=step_id,
                expected=expected,
                observed=observed,
                recommended_fix=recommended_fix_for_issue(code),
            )
        )


ScenarioHandler = Callable[[SimulationRunContext], Awaitable[dict[str, Any]]]


async def run_full_access_flow(
    request: FullAccessFlowRequest,
    *,
    capability: FullAccessFlowIsolationCapability | None = None,
) -> FullAccessFlowReport:
    _require_isolated_full_access_flow_capability(capability)
    selected_scenarios = _selected_scenario_ids(request.scenario_ids)
    run_started_at = datetime.now(tz=UTC)
    run_id = uuid.uuid4().hex
    start_at = _normalized_start_at(request.start_at)
    marker = f"IACS-E2E-{run_id}"
    recorder = SimulationRecorder()
    service = HardwareFreeAccessEventService(recorder)
    data: SyntheticDataSet | None = None
    scenario_results: list[SimulationScenarioResult] = []

    async with _RUN_LOCK, HardwareFreePatchScope(recorder):
        try:
            data = await create_synthetic_data(run_id, marker)
            context = SimulationRunContext(
                run_id=run_id,
                marker=marker,
                start_at=start_at,
                include_debug=request.include_debug,
                data=data,
                service=service,
                recorder=recorder,
            )
            for scenario_id in selected_scenarios:
                scenario_results.append(await _run_scenario(context, scenario_id))

            await telemetry.flush()
            all_events = await context.all_events()
            if request.cleanup:
                try:
                    await cleanup_synthetic_data(data, all_events)
                except Exception as exc:  # noqa: BLE001
                    # Preserve every owned cleanup failure in the simulator result for review.
                    context.add_issue(
                        "cleanup_failed",
                        severity="critical",
                        scenario_id="cleanup",
                        step_id="cleanup",
                        expected="Synthetic rows are removed without touching unrelated data.",
                        observed=str(exc),
                    )
            issues = context.issues
        except Exception as exc:  # noqa: BLE001
            # Return unexpected scenario failures as isolated-test evidence and still clean owned rows.
            issues = [
                SimulationIssue(
                    code="scenario_runner_failed",
                    severity="critical",
                    scenario_id="runner",
                    step_id="runner",
                    expected="Full access-flow simulation completes.",
                    observed=str(exc),
                    recommended_fix=recommended_fix_for_issue("scenario_runner_failed"),
                )
            ]
            all_events = []
            if data and request.cleanup:
                await cleanup_synthetic_data(data, all_events)

    finished_at = datetime.now(tz=UTC)
    summary = SimulationSummary(
        scenarios=len(scenario_results),
        steps=sum(result.steps for result in scenario_results),
        access_events=len(all_events),
        suppressed_reads=recorder.counts()["suppressed_reads"],
        anomalies=sum(len(event.anomalies) for event in all_events),
        simulated_gate_actions=len(recorder.gate_actions) + len(recorder.garage_actions),
        notification_intents=len(recorder.notification_intents),
        issues=len(issues),
    )
    return FullAccessFlowReport(
        run_id=run_id,
        status="failed" if issues else "passed",
        started_at=run_started_at,
        finished_at=finished_at,
        summary=summary,
        issues=issues,
        scenarios=scenario_results,
    )


def available_scenario_ids() -> tuple[str, ...]:
    return SCENARIO_IDS


def recommended_fix_for_issue(code: str) -> str:
    recommendations = {
        "wrong_direction": (
            "Update AccessEvidenceResolver._resolve_direction so a known vehicle whose person is not present can "
            "resolve as an entry during an active open-gate convoy, instead of treating every open/opening/"
            "closing gate read as an exit."
        ),
        "wrong_decision": "Review schedule/identity evaluation for the scenario and ensure granted known vehicles stay allowed.",
        "missing_event": "Check LPR debounce/session suppression for this scenario; an expected finalized access event was not created.",
        "unexpected_event_count": "Review debounce grouping and exact-plate/session suppression boundaries for this scenario.",
        "presence_mismatch": "Review direction classification and presence update ordering for granted events.",
        "missing_gate_action": "Review automatic gate-open eligibility and simulated gate action recording for granted closed-gate entries.",
        "unexpected_gate_action": "Review automatic gate-open eligibility; exits and already-open gate reads should not command the gate.",
        "missing_anomaly": "Review anomaly creation for denied unknown plates and duplicate movement states.",
        "unexpected_anomaly": "Review direction classification and duplicate-entry/duplicate-exit anomaly conditions.",
        "suppressed_read_mismatch": "Review exact-known-plate debounce and active vehicle-session suppression behavior.",
        "cleanup_failed": "Inspect the cleanup query guardrails and manually remove rows carrying the IACS-E2E marker if needed.",
        "scenario_runner_failed": "Inspect backend logs for the simulation runner exception and add a focused regression test.",
    }
    return recommendations.get(code, "Inspect the scenario evidence and add a focused regression test before changing production logic.")


async def create_synthetic_data(run_id: str, marker: str) -> SyntheticDataSet:
    token = run_id[:4].upper()
    schedule = Schedule(
        name=f"{marker} Always Access",
        description=marker,
        time_blocks={str(day): [{"start": "00:00", "end": "24:00"}] for day in range(7)},
    )
    people_specs = {
        "arrival": ("Ada", "Arrival", f"AA{token}11"),
        "exit": ("Eli", "Exit", f"BC{token}22"),
        "rapid": ("Rae", "Rapid", f"DX{token}33"),
        "multi_a": ("Mia", "Multi", f"EL{token}44"),
        "multi_b": ("Mo", "Multi", f"FM{token}55"),
        "convoy_a": ("Cora", "Convoy", f"GP{token}66"),
        "convoy_b": ("Cian", "Convoy", f"HZ{token}77"),
        "convoy_c": ("Cleo", "Convoy", f"JQ{token}88"),
    }

    async with AsyncSessionLocal() as session:
        session.add(schedule)
        await session.flush()
        people: dict[str, SyntheticVehiclePerson] = {}
        for key, (first_name, last_name, plate) in people_specs.items():
            person = Person(
                first_name=f"{first_name} {token}",
                last_name=last_name,
                display_name=f"{first_name} {last_name} {token}",
                schedule_id=schedule.id,
                notes=marker,
                is_active=True,
                garage_door_entity_ids=[],
            )
            session.add(person)
            await session.flush()
            vehicle = Vehicle(
                person_id=person.id,
                schedule_id=schedule.id,
                registration_number=plate,
                make="Simulation",
                model=key,
                color="Blue",
                description=marker,
                is_active=True,
            )
            session.add(vehicle)
            await session.flush()
            session.add(VehiclePersonAssignment(vehicle_id=vehicle.id, person_id=person.id))
            people[key] = SyntheticVehiclePerson(
                key=key,
                person_id=person.id,
                vehicle_id=vehicle.id,
                registration_number=plate,
                display_name=person.display_name,
            )
        await session.commit()
    return SyntheticDataSet(marker=marker, schedule_id=schedule.id, people=people)


async def cleanup_synthetic_data(data: SyntheticDataSet, events: Sequence[AccessEvent]) -> None:
    person_ids = [person.person_id for person in data.people.values()]
    vehicle_ids = [person.vehicle_id for person in data.people.values()]

    async with AsyncSessionLocal() as session:
        selected_events = list(events)
        if not selected_events:
            rows = (
                await session.scalars(
                    select(AccessEvent)
                    .options(selectinload(AccessEvent.anomalies))
                    .where(AccessEvent.source == SIMULATION_SOURCE)
                    .order_by(AccessEvent.occurred_at.asc(), AccessEvent.id.asc())
                )
            ).all()
            selected_events = [
                event for event in rows if _event_simulation_payload(event).get("marker") == data.marker
            ]
        event_ids = [event.id for event in selected_events]
        anomaly_ids = (
            list(
                (
                    await session.scalars(
                        select(Anomaly.id).where(Anomaly.event_id.in_(event_ids))
                    )
                ).all()
            )
            if event_ids
            else []
        )
        ingest_ids = list(await session.scalars(select(LprIngestEvent.id).where(
            LprIngestEvent.source == SIMULATION_SOURCE,
            LprIngestEvent.normalized_payload["raw_payload"]["simulation"]["marker"].astext == data.marker,
        )))
        saga_ids = list(
            (
                await session.scalars(
                    select(MovementSagaRecord.id).where(
                        MovementSagaRecord.source == SIMULATION_SOURCE,
                        or_(
                            MovementSagaRecord.access_event_id.in_(event_ids),
                            MovementSagaRecord.person_id.in_(person_ids),
                            MovementSagaRecord.vehicle_id.in_(vehicle_ids),
                            MovementSagaRecord.id.in_(select(LprIngestEvent.movement_saga_id).where(
                                LprIngestEvent.id.in_(ingest_ids))),
                        ),
                    )
                )
            ).all()
        )
        movement_session_ids: list[uuid.UUID] = []
        if event_ids or saga_ids:
            movement_session_ids = list(
                (
                    await session.scalars(
                        select(MovementSessionRecord.id).where(
                            MovementSessionRecord.source == SIMULATION_SOURCE,
                            or_(
                                MovementSessionRecord.access_event_id.in_(event_ids),
                                MovementSessionRecord.movement_saga_id.in_(saga_ids),
                            ),
                        )
                    )
                ).all()
            )
        command_ids: list[uuid.UUID] = []
        if event_ids or saga_ids:
            command_ids = list(
                (
                    await session.scalars(
                        select(GateCommandRecord.id).where(
                            GateCommandRecord.source == SIMULATION_SOURCE,
                            or_(
                                GateCommandRecord.access_event_id.in_(event_ids),
                                GateCommandRecord.movement_saga_id.in_(saga_ids),
                            ),
                        )
                    )
                ).all()
            )
        # Cleanup may erase only synthetic verified receipts, never uncertainty.
        if command_ids:
            targets = list(await session.scalars(select(AccessDeviceCommandRecord).where(
                AccessDeviceCommandRecord.gate_command_id.in_(command_ids))))
            if any(target.state in {"attempting", "unknown", "leased"}
                   or target.accepted is True and not target.verification_observation_id
                   for target in targets):
                raise RuntimeError("Synthetic cleanup retains uncertain/accepted-unverified command journals.")
        if await session.scalar(select(HaPresenceEffect.id).where(
            or_(HaPresenceEffect.person_id.in_(person_ids), HaPresenceEffect.event_id.in_(event_ids)),
            HaPresenceEffect.state.in_(["attempting", "accepted", "unknown"]),
        ).limit(1)) is not None:
            raise RuntimeError("Synthetic cleanup retains attempted HA effect journals.")
        window_ids = list(await session.scalars(select(LprWindowMember.window_id).where(
            LprWindowMember.ingest_id.in_(ingest_ids)).distinct()))
        if window_ids and await session.scalar(select(LprWindowMember.ingest_id).where(
            LprWindowMember.window_id.in_(window_ids), LprWindowMember.ingest_id.not_in(ingest_ids),
        ).limit(1)) is not None:
            raise RuntimeError("Synthetic cleanup cannot delete a window containing unrelated evidence.")
        if event_ids:
            await session.execute(delete(AccessCompletionWork).where(AccessCompletionWork.event_id.in_(event_ids)))
        if ingest_ids:
            await session.execute(delete(MovementSessionObservation).where(MovementSessionObservation.ingest_id.in_(ingest_ids)))
            await session.execute(delete(LprObservationToken).where(LprObservationToken.ingest_id.in_(ingest_ids)))
            await session.execute(delete(LprWindowMember).where(LprWindowMember.ingest_id.in_(ingest_ids)))
            await session.execute(update(LprIngestEvent).where(LprIngestEvent.id.in_(ingest_ids)).values(window_id=None))
        if window_ids:
            await session.execute(update(LprDebounceWindow).where(LprDebounceWindow.id.in_(window_ids)).values(
                first_ingest_id=None, best_ingest_id=None, anchor_ingest_id=None, merged_into=None))
            await session.execute(delete(LprDebounceWindow).where(LprDebounceWindow.id.in_(window_ids)))
        if ingest_ids:
            await session.execute(delete(LprIngestEvent).where(LprIngestEvent.id.in_(ingest_ids)))
        await session.execute(delete(AutomationRun).where(
            AutomationRun.source == "access_event", AutomationRun.trigger_payload["id"].astext.in_([str(i) for i in event_ids])))
        observation_ids = (
            list(
                (
                    await session.scalars(
                        select(AccessDeviceCommandRecord.verification_observation_id).where(
                            AccessDeviceCommandRecord.gate_command_id.in_(command_ids),
                            AccessDeviceCommandRecord.verification_observation_id.is_not(None),
                        )
                    )
                ).all()
            )
            if command_ids
            else []
        )
        notification_run_ids = [
            uuid.uuid5(event_id, "access.authorized_entry.notification") for event_id in event_ids
        ] + [
            uuid.uuid5(anomaly_id, "access.anomaly.notification") for anomaly_id in anomaly_ids
        ]
        trace_ids = [
            str(((event.raw_payload or {}).get("telemetry") or {}).get("trace_id"))
            for event in selected_events
            if isinstance(event.raw_payload, dict)
            and isinstance((event.raw_payload or {}).get("telemetry"), dict)
            and ((event.raw_payload or {}).get("telemetry") or {}).get("trace_id")
        ]
        audit_rows = (
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.action.in_(["gate.open.automatic", "garage_door.open.automatic"]),
                )
            )
        ).all()
        for row in audit_rows:
            metadata = row.metadata_ if isinstance(row.metadata_, dict) else {}
            if metadata.get("access_event_id") in {str(event_id) for event_id in event_ids}:
                await session.delete(row)

        if person_ids:
            await session.execute(delete(Presence).where(Presence.person_id.in_(person_ids)))
        if notification_run_ids:
            await session.execute(delete(NotificationRun).where(NotificationRun.id.in_(notification_run_ids)))
        if command_ids:
            await session.execute(
                delete(AccessDeviceCommandRecord).where(
                    AccessDeviceCommandRecord.gate_command_id.in_(command_ids)
                )
            )
            await session.execute(delete(GateCommandRecord).where(GateCommandRecord.id.in_(command_ids)))
        if movement_session_ids:
            await session.execute(
                delete(MovementSessionRecord).where(MovementSessionRecord.id.in_(movement_session_ids))
            )
        if observation_ids:
            await session.execute(delete(GateStateObservation).where(GateStateObservation.id.in_(observation_ids)))
        if event_ids:
            await session.execute(delete(Anomaly).where(Anomaly.event_id.in_(event_ids)))
        if trace_ids:
            await session.execute(delete(TelemetrySpan).where(TelemetrySpan.trace_id.in_(trace_ids)))
            await session.execute(delete(TelemetryTrace).where(TelemetryTrace.trace_id.in_(trace_ids)))
        if saga_ids:
            await session.execute(delete(MovementSagaRecord).where(MovementSagaRecord.id.in_(saga_ids)))
        if event_ids:
            await session.execute(delete(AccessEvent).where(AccessEvent.id.in_(event_ids)))
        if vehicle_ids:
            await session.execute(
                delete(VehiclePersonAssignment).where(VehiclePersonAssignment.vehicle_id.in_(vehicle_ids))
            )
            await session.execute(
                delete(Vehicle).where(Vehicle.id.in_(vehicle_ids), Vehicle.description == data.marker)
            )
        if person_ids:
            await session.execute(delete(Person).where(Person.id.in_(person_ids), Person.notes == data.marker))
        await session.execute(delete(Schedule).where(Schedule.id == data.schedule_id, Schedule.description == data.marker))
        await invalidate_people_in_session(session, person_ids, reason="synthetic_cleanup")
        await session.commit()


async def _run_scenario(context: SimulationRunContext, scenario_id: str) -> SimulationScenarioResult:
    handler = _scenario_handlers()[scenario_id]
    before = context.recorder.counts()
    issues_before = len(context.issues)
    steps_before = context.steps_run
    evidence = await handler(context)
    await context.flush()
    events = await context.events_for_scenario(scenario_id)
    issues = [issue for issue in context.issues[issues_before:] if issue.scenario_id == scenario_id]
    after = context.recorder.counts()
    return SimulationScenarioResult(
        scenario_id=scenario_id,
        status="failed" if issues else "passed",
        steps=context.steps_run - steps_before,
        access_event_ids=[str(event.id) for event in events],
        suppressed_reads=after["suppressed_reads"] - before["suppressed_reads"],
        anomalies=sum(len(event.anomalies) for event in events),
        gate_actions=after["gate_actions"] - before["gate_actions"],
        notification_intents=after["notification_intents"] - before["notification_intents"],
        evidence=evidence,
        issue_codes=[issue.code for issue in issues],
        debug=_scenario_debug(context, events) if context.include_debug else None,
    )


def _scenario_handlers() -> dict[str, ScenarioHandler]:
    return {
        "known_arrival_closed_gate": _scenario_known_arrival_closed_gate,
        "known_exit_open_gate": _scenario_known_exit_open_gate,
        "rapid_same_vehicle_reads": _scenario_rapid_same_vehicle_reads,
        "multiple_arrivals_under_two_minutes": _scenario_multiple_arrivals_under_two_minutes,
        "open_gate_convoy_arrivals": _scenario_open_gate_convoy_arrivals,
        "multiple_exits_same_gate_open": _scenario_multiple_exits_same_gate_open,
        "unknown_plate_denied": _scenario_unknown_plate_denied,
    }


async def _scenario_known_arrival_closed_gate(context: SimulationRunContext) -> dict[str, Any]:
    scenario_id = "known_arrival_closed_gate"
    person = context.data.people["arrival"]
    await context.reset_scenario({"arrival": PresenceState.EXITED})
    await context.inject_read(scenario_id, "arrival", person.registration_number, offset_seconds=0, gate_state="closed")
    events = await context.events_for_scenario(scenario_id)
    event = _single_event_or_issue(context, scenario_id, "arrival", events, person.registration_number)
    if event:
        _expect_event(context, scenario_id, "arrival", event, AccessDirection.ENTRY, AccessDecision.GRANTED)
        _expect_anomalies(context, scenario_id, "arrival", event, [])
    await _expect_presence(context, scenario_id, "arrival", "arrival", PresenceState.PRESENT)
    _expect_gate_action_count(context, scenario_id, "arrival", person.registration_number, expected=1)
    return {"expected": "Known closed-gate read creates one granted entry and opens the gate."}


async def _scenario_known_exit_open_gate(context: SimulationRunContext) -> dict[str, Any]:
    scenario_id = "known_exit_open_gate"
    person = context.data.people["exit"]
    await context.reset_scenario({"exit": PresenceState.PRESENT})
    await context.inject_read(scenario_id, "exit", person.registration_number, offset_seconds=300, gate_state="open")
    events = await context.events_for_scenario(scenario_id)
    event = _single_event_or_issue(context, scenario_id, "exit", events, person.registration_number)
    if event:
        _expect_event(context, scenario_id, "exit", event, AccessDirection.EXIT, AccessDecision.GRANTED)
        _expect_anomalies(context, scenario_id, "exit", event, [])
    await _expect_presence(context, scenario_id, "exit", "exit", PresenceState.EXITED)
    _expect_gate_action_count(context, scenario_id, "exit", person.registration_number, expected=0)
    return {"expected": "Known open-gate read for a present person creates one granted exit."}


async def _scenario_rapid_same_vehicle_reads(context: SimulationRunContext) -> dict[str, Any]:
    scenario_id = "rapid_same_vehicle_reads"
    person = context.data.people["rapid"]
    await context.reset_scenario({"rapid": PresenceState.EXITED})
    near_read = f"{person.registration_number[:-1]}8"
    await context.inject_read(
        scenario_id,
        "near-read",
        near_read,
        offset_seconds=600,
        gate_state="closed",
        confidence=0.64,
        flush=False,
    )
    await context.inject_read(
        scenario_id,
        "exact-read",
        person.registration_number,
        offset_seconds=601,
        gate_state="closed",
        confidence=0.98,
        flush=False,
    )
    await context.inject_read(
        scenario_id,
        "trailing-read",
        person.registration_number,
        offset_seconds=602,
        gate_state="closed",
        confidence=0.97,
    )
    events = await context.events_for_scenario(scenario_id)
    event = _single_event_or_issue(context, scenario_id, "exact-read", events, person.registration_number)
    if event:
        _expect_event(context, scenario_id, "exact-read", event, AccessDirection.ENTRY, AccessDecision.GRANTED)
        candidate_count = ((event.raw_payload or {}).get("debounce") or {}).get("candidate_count")
        if candidate_count != 2:
            context.add_issue(
                "unexpected_event_count",
                scenario_id=scenario_id,
                step_id="exact-read",
                expected={"candidate_count": 2},
                observed={"candidate_count": candidate_count},
            )
    suppressed = _suppressed_reads(context, scenario_id)
    if len(suppressed) < 1:
        context.add_issue(
            "suppressed_read_mismatch",
            scenario_id=scenario_id,
            step_id="trailing-read",
            expected="At least one trailing duplicate read is suppressed.",
            observed=suppressed,
        )
    return {"expected": "Rapid near/exact/trailing reads create one event and suppress trailing noise."}


async def _scenario_multiple_arrivals_under_two_minutes(context: SimulationRunContext) -> dict[str, Any]:
    scenario_id = "multiple_arrivals_under_two_minutes"
    people = [context.data.people["multi_a"], context.data.people["multi_b"]]
    await context.reset_scenario({"multi_a": PresenceState.EXITED, "multi_b": PresenceState.EXITED})
    for index, person in enumerate(people):
        await context.inject_read(
            scenario_id,
            f"arrival-{index + 1}",
            person.registration_number,
            offset_seconds=1200 + index * 75,
            gate_state="closed",
        )
    events = await context.events_for_scenario(scenario_id)
    _expect_event_count(context, scenario_id, "arrivals", events, expected=2)
    for index, person in enumerate(people):
        event = _event_for_registration(events, person.registration_number)
        if event:
            _expect_event(context, scenario_id, f"arrival-{index + 1}", event, AccessDirection.ENTRY, AccessDecision.GRANTED)
            _expect_anomalies(context, scenario_id, f"arrival-{index + 1}", event, [])
        await _expect_presence(context, scenario_id, f"arrival-{index + 1}", person.key, PresenceState.PRESENT)
    return {"expected": "Two different known vehicles under two minutes apart create separate entries."}


async def _scenario_open_gate_convoy_arrivals(context: SimulationRunContext) -> dict[str, Any]:
    scenario_id = "open_gate_convoy_arrivals"
    people = [context.data.people["convoy_a"], context.data.people["convoy_b"], context.data.people["convoy_c"]]
    await context.reset_scenario({person.key: PresenceState.EXITED for person in people})
    await context.inject_read(scenario_id, "lead-arrival", people[0].registration_number, offset_seconds=1800, gate_state="closed")
    for index, person in enumerate(people[1:], start=2):
        await context.inject_read(
            scenario_id,
            f"convoy-arrival-{index}",
            person.registration_number,
            offset_seconds=1800 + index * 20,
            gate_state="open",
        )
    events = await context.events_for_scenario(scenario_id)
    _expect_event_count(context, scenario_id, "convoy", events, expected=3)
    for index, person in enumerate(people):
        step_id = "lead-arrival" if index == 0 else f"convoy-arrival-{index + 1}"
        event = _event_for_registration(events, person.registration_number)
        if event:
            _expect_event(context, scenario_id, step_id, event, AccessDirection.ENTRY, AccessDecision.GRANTED)
            _expect_anomalies(context, scenario_id, step_id, event, [])
        await _expect_presence(context, scenario_id, step_id, person.key, PresenceState.PRESENT)
    _expect_gate_action_count(context, scenario_id, "lead-arrival", people[0].registration_number, expected=1)
    return {
        "expected": (
            "The lead vehicle opens the gate; following not-present known vehicles read while open are still entries."
        )
    }


async def _scenario_multiple_exits_same_gate_open(context: SimulationRunContext) -> dict[str, Any]:
    scenario_id = "multiple_exits_same_gate_open"
    people = [context.data.people["multi_a"], context.data.people["multi_b"]]
    await context.reset_scenario({"multi_a": PresenceState.PRESENT, "multi_b": PresenceState.PRESENT})
    for index, person in enumerate(people):
        await context.inject_read(
            scenario_id,
            f"exit-{index + 1}",
            person.registration_number,
            offset_seconds=2700 + index * 20,
            gate_state="open",
        )
    events = await context.events_for_scenario(scenario_id)
    _expect_event_count(context, scenario_id, "exits", events, expected=2)
    for index, person in enumerate(people):
        event = _event_for_registration(events, person.registration_number)
        if event:
            _expect_event(context, scenario_id, f"exit-{index + 1}", event, AccessDirection.EXIT, AccessDecision.GRANTED)
            _expect_anomalies(context, scenario_id, f"exit-{index + 1}", event, [])
        await _expect_presence(context, scenario_id, f"exit-{index + 1}", person.key, PresenceState.EXITED)
    return {"expected": "Multiple present people can exit during the same open-gate period without duplicate-exit anomalies."}


async def _scenario_unknown_plate_denied(context: SimulationRunContext) -> dict[str, Any]:
    scenario_id = "unknown_plate_denied"
    unknown_plate = f"UNK{context.run_id[:4].upper()}99"
    await context.reset_scenario({})
    await context.inject_read(scenario_id, "unknown", unknown_plate, offset_seconds=3600, gate_state="closed")
    events = await context.events_for_scenario(scenario_id)
    event = _single_event_or_issue(context, scenario_id, "unknown", events, unknown_plate)
    if event:
        _expect_event(context, scenario_id, "unknown", event, AccessDirection.DENIED, AccessDecision.DENIED)
        _expect_anomalies(context, scenario_id, "unknown", event, [AnomalyType.UNAUTHORIZED_PLATE])
    return {"expected": "Unknown closed-gate read is denied and creates an unauthorized-plate anomaly."}


def _selected_scenario_ids(requested: list[str] | None) -> list[str]:
    if not requested:
        return list(SCENARIO_IDS)
    unknown = sorted(set(requested) - set(SCENARIO_IDS))
    if unknown:
        raise ValueError(f"Unknown simulation scenario id: {', '.join(unknown)}")
    return list(dict.fromkeys(requested))


def _normalized_start_at(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(tz=UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _read_simulation_payload(read: PlateRead) -> dict[str, Any]:
    simulation = (read.raw_payload or {}).get("simulation")
    return simulation if isinstance(simulation, dict) else {}


def _event_simulation_payload(event: AccessEvent) -> dict[str, Any]:
    raw_payload = event.raw_payload if isinstance(event.raw_payload, dict) else {}
    best = raw_payload.get("best")
    best_payload = best if isinstance(best, dict) else {}
    simulation = raw_payload.get("simulation") or best_payload.get("simulation")
    return simulation if isinstance(simulation, dict) else {}


def _event_for_registration(events: Sequence[AccessEvent], registration_number: str) -> AccessEvent | None:
    return next((event for event in events if event.registration_number == registration_number), None)


def _single_event_or_issue(
    context: SimulationRunContext,
    scenario_id: str,
    step_id: str,
    events: Sequence[AccessEvent],
    registration_number: str,
) -> AccessEvent | None:
    event = _event_for_registration(events, registration_number)
    if event:
        return event
    context.add_issue(
        "missing_event",
        scenario_id=scenario_id,
        step_id=step_id,
        expected=f"One access event for {registration_number}.",
        observed=[event.registration_number for event in events],
    )
    return None


def _expect_event_count(
    context: SimulationRunContext,
    scenario_id: str,
    step_id: str,
    events: Sequence[AccessEvent],
    *,
    expected: int,
) -> None:
    if len(events) != expected:
        context.add_issue(
            "unexpected_event_count",
            scenario_id=scenario_id,
            step_id=step_id,
            expected=expected,
            observed=len(events),
        )


def _expect_event(
    context: SimulationRunContext,
    scenario_id: str,
    step_id: str,
    event: AccessEvent,
    direction: AccessDirection,
    decision: AccessDecision,
) -> None:
    if event.direction != direction:
        context.add_issue(
            "wrong_direction",
            scenario_id=scenario_id,
            step_id=step_id,
            expected=direction.value,
            observed=event.direction.value,
        )
    if event.decision != decision:
        context.add_issue(
            "wrong_decision",
            scenario_id=scenario_id,
            step_id=step_id,
            expected=decision.value,
            observed=event.decision.value,
        )


async def _expect_presence(
    context: SimulationRunContext,
    scenario_id: str,
    step_id: str,
    person_key: str,
    state: PresenceState,
) -> None:
    observed = await context.presence_for(person_key)
    if observed != state:
        context.add_issue(
            "presence_mismatch",
            scenario_id=scenario_id,
            step_id=step_id,
            expected=state.value,
            observed=observed.value if observed else None,
        )


def _expect_anomalies(
    context: SimulationRunContext,
    scenario_id: str,
    step_id: str,
    event: AccessEvent,
    expected: Sequence[AnomalyType],
) -> None:
    observed = [anomaly.anomaly_type for anomaly in event.anomalies]
    if sorted(item.value for item in observed) == sorted(item.value for item in expected):
        return
    code = "missing_anomaly" if expected else "unexpected_anomaly"
    context.add_issue(
        code,
        scenario_id=scenario_id,
        step_id=step_id,
        expected=[item.value for item in expected],
        observed=[item.value for item in observed],
    )


def _expect_gate_action_count(
    context: SimulationRunContext,
    scenario_id: str,
    step_id: str,
    registration_number: str,
    *,
    expected: int,
) -> None:
    observed = [
        action
        for action in context.recorder.gate_actions
        if action.get("registration_number") == registration_number
    ]
    if len(observed) == expected:
        return
    context.add_issue(
        "missing_gate_action" if len(observed) < expected else "unexpected_gate_action",
        scenario_id=scenario_id,
        step_id=step_id,
        expected=expected,
        observed=len(observed),
    )


def _suppressed_reads(context: SimulationRunContext, scenario_id: str) -> list[dict[str, Any]]:
    return [
        event["payload"]
        for event in context.recorder.realtime_events
        if event["type"] == "plate_read.suppressed" and event["payload"].get("scenario_id") == scenario_id
    ]


def _scenario_debug(context: SimulationRunContext, events: Sequence[AccessEvent]) -> dict[str, Any]:
    return {
        "events": [_event_debug(event) for event in events],
        "gate_actions": list(context.recorder.gate_actions),
        "notification_intents": list(context.recorder.notification_intents),
        "suppressed_reads": [
            event for event in context.recorder.realtime_events if event["type"] == "plate_read.suppressed"
        ],
    }


def _event_debug(event: AccessEvent) -> dict[str, Any]:
    return {
        "id": str(event.id),
        "registration_number": event.registration_number,
        "direction": event.direction.value,
        "decision": event.decision.value,
        "occurred_at": event.occurred_at.isoformat(),
        "anomalies": [anomaly.anomaly_type.value for anomaly in event.anomalies],
        "direction_resolution": (event.raw_payload or {}).get("direction_resolution")
        if isinstance(event.raw_payload, dict)
        else None,
    }
