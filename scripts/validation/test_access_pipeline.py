"""Full access persistence regressions, exclusively in the isolated harness."""
from test_recovery_boundaries import isolated_resources as isolated_resources
import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text

assert {p.name for p in Path('/sys/class/net').iterdir()} == {'lo'}
assert '@127.0.0.1:5432/iacs_validation_' in os.environ.get('IACS_DATABASE_URL', '')

from app.db.session import AsyncSessionLocal, engine
from app.models import AccessDevice, AccessDeviceCommandRecord, AccessDeviceProviderBinding, AccessEvent, Anomaly, AuditLog, GateCommandRecord, HaPresenceDesired, LprCoordinatorState, LprDebounceWindow, LprWindowMember, LprIngestEvent, AccessCompletionWork, MovementSagaRecord, MovementSessionRecord, NotificationRun, Person, Presence, Schedule, Vehicle, VisitorPass, VisitorPassReservationRecord
from app.models.enums import AccessDecision, AccessDirection, MovementSagaState, PresenceState, VisitorPassStatus, VisitorPassType
from app.modules.gate.base import CommandDelivery, GateState
from app.modules.access_devices.base import AccessDeviceCommandResult, AccessDeviceStateObservation
from app.services import gate_controller as gate_adapter
from app.services import access_devices as devices_owner, access_device_configuration as configuration_owner
from app.services.access_device_commands import AccessDeviceCommandJournal
from app.services.access_devices import AccessDeviceService
from app.modules.lpr.base import PlateRead
from app.modules.lpr.ubiquiti import UbiquitiLprAdapter
from app.modules.unifi_protect.plate_track import PlateFrame, PlateTrackRequest
from app.services import access_events as owner
from app.services.access import hardware, execution, authorization
from app.services.access.pipeline_contracts import TrustedGateObservation
from app.services.access.recovery_queue import park_in_session
from app.services.access.completion_store import AccessCompletionStore
from app.services.access.activity import activity_detail
from app.services.durable_work import WorkWake
from app.services.lpr_timing import LprTimingRecorder
from app.services.unifi_protect_contracts import PlateUpdate, ProtectEvidenceGeneration
from app.services.access.completion_media import AccessCompletionStages
from app.services.access.completion_worker import AccessCompletionOwner, CompletionStageOwners
from app.services.access.publication import AccessPublicationStore
from app.services.access.publication_worker import AccessPublicationLane
from app.services.realtime_contracts import RealtimePublishReceipt
from app.services.snapshots import get_snapshot_manager
from access_window_fixture import claimed_window
from app.services.access.reads import EXTERNAL_ADMISSION_PAYLOAD_KEY, GATE_OBSERVATION_PAYLOAD_KEY, KNOWN_VEHICLE_PLATE_MATCH_PAYLOAD_KEY
from app.services.movement import sessions as movement_sessions_owner
from app.services.vehicle_visual_detections import VehiclePresenceTracker
from app.services import movement_reconciliation as reconciliation
from app.services.gate_commands import GateCommandCoordinator
from app.services.notifications import NotificationService
from app.services.settings import get_runtime_config

pytestmark = pytest.mark.asyncio


class Trace:
    trace_id = 'synthetic-access-trace'
    def start_span(self, *args, **kwargs): return self
    def record_span(self, *args, **kwargs): pass
    def finish(self, *args, **kwargs): pass


class Harness:
    def __init__(self, runtime):
        self.runtime = runtime
        self.gate_calls = []
        self.enrichment_calls = []
        self.events = []
        self.presence_effects = []
        self.gate_accepted = True
        self.result_state = GateState.OPENING
        self.physical_state = GateState.CLOSED
        self.garage_provider = None
        self.publications = []
        self.devices = AccessDeviceService()
        self.on_gate = None
        self.notifications = NotificationService()

    async def current_state(self):
        return self.physical_state

    async def observe_state(self, binding, *, runtime_config=None):
        if binding.external_id == "cover.synthetic_garage":
            assert self.garage_provider is not None
            return await self.garage_provider.observe_state(binding, runtime_config=runtime_config)
        assert binding.external_id == "cover.synthetic_entry"
        return AccessDeviceStateObservation(self.physical_state, datetime.now(UTC))

    async def command_cover(self, binding, action, reason, *, runtime_config=None):
        if binding.external_id == "cover.synthetic_garage":
            assert self.garage_provider is not None
            return await self.garage_provider.command_cover(binding, action, reason, runtime_config=runtime_config)
        assert binding.external_id == "cover.synthetic_entry" and action == "open"
        self.gate_calls.append(reason)
        # Real adapter/coordinator/journal must commit authorization and the
        # exact target attempt before any provider I/O becomes possible.
        async with AsyncSessionLocal() as session:
            child = await session.scalar(select(AccessDeviceCommandRecord).where(
                AccessDeviceCommandRecord.gate_command_id.is_not(None)).order_by(AccessDeviceCommandRecord.created_at.desc()).limit(1))
            assert child and child.state == "attempting" and child.attempted_at
            command = await session.get(GateCommandRecord, child.gate_command_id)
            assert command and command.movement_saga_id and command.access_event_id
            event = await session.get(AccessEvent, command.access_event_id)
            assert event.decision == AccessDecision.GRANTED
            saga = await session.get(MovementSagaRecord, command.movement_saga_id)
            assert saga.admission_status == "pending" and not saga.presence_committed
            reservation = await session.scalar(select(VisitorPassReservationRecord).where(
                VisitorPassReservationRecord.access_event_id == event.id))
            if reservation:
                visitor = await session.get(VisitorPass, reservation.visitor_pass_id)
                assert reservation.state == "reserved" and visitor.arrival_event_id is None
        if self.on_gate:
            await self.on_gate()
        if self.gate_accepted:
            self.physical_state = self.result_state
        return AccessDeviceCommandResult(self.gate_accepted, self.physical_state, "Synthetic gate result",
            provider="home_assistant", external_id=binding.external_id,
            delivery=CommandDelivery.ACCEPTED if self.gate_accepted else CommandDelivery.REJECTED)

    async def record_open_observation(self):
        self.physical_state = GateState.OPEN
        async with AsyncSessionLocal() as session:
            child = await session.scalar(select(AccessDeviceCommandRecord).where(
                AccessDeviceCommandRecord.gate_command_id.is_not(None)))
        assert child is not None
        await AccessDeviceCommandJournal().reconcile_observation(child.id,
            binding_fingerprint=child.binding_fingerprint,
            observation={"provider": "home_assistant", "state": "open", "observed_at": datetime.now(UTC)})

    async def lookup(self, registration_number, **kwargs):
        self.enrichment_calls.append('vehicle_job')
        return None

    async def snapshot(self, event, **kwargs):
        self.enrichment_calls.append('snapshot')

    async def visual(self, *args, **kwargs):
        self.enrichment_calls.append('visual')
        return {'observed_vehicle_color': 'Blue', 'source': 'synthetic'}

    async def publish(self, name, payload):
        self.events.append(name)
        self.publications.append((name, payload))
        return RealtimePublishReceipt('in_process', True)

    async def presence_effect(self, person, event, **kwargs):
        async with AsyncSessionLocal() as s:
            presence = await s.get(Presence, person.id)
            assert presence and presence.last_event_id == event.id
        self.presence_effects.append(event.id)

    def service(self, *, plate_tracks=None, wake=None):
        service = owner.AccessEventService(plate_tracks=plate_tracks, wake=wake)
        service._runtime = self.runtime
        return service


@pytest_asyncio.fixture
async def h(monkeypatch):
    async with AsyncSessionLocal() as s:
        await s.execute(text('TRUNCATE ha_presence_effect_resolutions, ha_presence_effects, ha_presence_targets, ha_presence_desired, ha_presence_coordinator, lpr_coordinator_state, people, vehicles, access_events, visitor_passes, visitor_pass_reservations, movement_sagas, movement_sessions, gate_command_records, access_device_command_records, access_devices, gate_state_observations, lpr_ingest_events, notification_runs, audit_logs CASCADE'))
        await s.commit()
    runtime = replace(await get_runtime_config(), site_timezone='Europe/London', schedule_default_policy='allow', lpr_zone_filter_mode='shadow', home_assistant_url='http://synthetic.invalid', home_assistant_token='synthetic-only', gate_control_provider='home_assistant', gate_failover_provider='none', gate_admission_device_key='synthetic_entry')
    fake = Harness(runtime)
    async with AsyncSessionLocal() as session:
        gate = AccessDevice(key="synthetic_entry", name="Synthetic entry", kind="gate", enabled=True, open_for_access=True)
        gate.provider_bindings = [AccessDeviceProviderBinding(provider="home_assistant", external_id="cover.synthetic_entry", enabled=True, config={})]
        session.add(gate)
        await session.commit()
    async def current_runtime(*_args):
        return fake.runtime
    monkeypatch.setattr(owner, 'get_runtime_config', current_runtime)
    for module in (execution, authorization, devices_owner, configuration_owner):
        monkeypatch.setattr(module, 'get_runtime_config_for_session', current_runtime)
    monkeypatch.setattr(devices_owner, 'get_runtime_config', current_runtime)
    monkeypatch.setattr(devices_owner, 'get_access_device_provider', lambda name: fake)
    monkeypatch.setattr(devices_owner, 'COMMAND_CONFIRMATION_TIMEOUT_SECONDS', 0)
    monkeypatch.setattr(devices_owner, 'CLOSE_COMMAND_CONFIRMATION_TIMEOUT_SECONDS', 0)
    monkeypatch.setattr(owner, 'is_maintenance_mode_active', AsyncMock(return_value=False))
    monkeypatch.setattr(owner.telemetry, 'start_trace', lambda *a, **kw: Trace())
    monkeypatch.setattr(owner, 'get_lpr_zone_shadow_service', lambda: SimpleNamespace(record_decision=AsyncMock()))
    monkeypatch.setattr(owner, 'get_gate_controller', lambda name: fake)
    monkeypatch.setattr(hardware, 'get_gate_command_coordinator', lambda: GateCommandCoordinator(lambda name: gate_adapter.AccessDeviceGateController(fake.devices)))
    monkeypatch.setattr(hardware, 'get_access_device_service', lambda: fake.devices)
    monkeypatch.setattr(owner.event_bus, 'publish', fake.publish)
    yield fake
    await engine.dispose()


async def resident(state=PresenceState.EXITED):
    async with AsyncSessionLocal() as s:
        person = Person(display_name='Synthetic resident', is_active=True)
        vehicle = Vehicle(registration_number='SYNTH01', owner=person, is_active=True)
        s.add_all([person, vehicle]); await s.flush()
        s.add(Presence(person_id=person.id, state=state, last_changed_at=datetime.now(UTC)-timedelta(days=1)))
        await s.commit()
        return person.id, vehicle.id


@dataclass(frozen=True)
class FixturePlateRead(PlateRead):
    # Test-owned provenance is a typed argument, never a webhook payload flag.
    observation: TrustedGateObservation | None = None


def read(plate='SYNTH01', gate='closed', *, at=None, source='synthetic-access', **payload):
    at = at or datetime.now(UTC)
    return FixturePlateRead(registration_number=plate, confidence=.99, source=source, captured_at=at,
                     raw_payload={GATE_OBSERVATION_PAYLOAD_KEY: {'state': gate, 'observed_at': at.isoformat()}, **payload},
                     observation=TrustedGateObservation(GateState(gate), at, controller='synthetic-access'))


async def process(service, plate_read):
    assert isinstance(plate_read, FixturePlateRead) and plate_read.observation is not None
    await service.enqueue_plate_read(plate_read, observation=plate_read.observation)
    coordinator = await service._pipeline.acquire_coordinator()
    if coordinator is None:
        return  # The concurrent real owner, not another execution path, proceeds.
    try:
        ingest = await service._pipeline.claim_next_read(coordinator)
        if ingest is not None:
            immediate = await service._handle_queued_read(ingest)
            if immediate is not None:
                await service._finalize_window(immediate)
        while window := await service._pipeline.next_flush_window(coordinator, quiet_seconds=0, max_seconds=0):
            await service._finalize_window(window)
    finally:
        await service._pipeline.release_coordinator(coordinator)


async def complete_optional(h):
    stages = AccessCompletionStages(visual=SimpleNamespace(recent_match=h.visual),
        snapshots=get_snapshot_manager(), protect=SimpleNamespace(configured=AsyncMock(return_value=False)))
    store = AccessCompletionStore()
    publication = AccessPublicationLane(AccessPublicationStore(), owner.event_bus)
    worker = AccessCompletionOwner(store, CompletionStageOwners(
        stages.visual, stages.snapshot, stages.visitor_link, stages.zone_shadow), publication)
    while claims := await store.claim(2):
        await asyncio.gather(*(worker._process(claim) for claim in claims))
    while claim := await publication.store.claim():
        await publication.deliver(claim)


async def publish_current():
    lane = AccessPublicationLane(AccessPublicationStore(), owner.event_bus)
    while claim := await lane.store.claim():
        await lane.deliver(claim)


async def rows(model):
    async with AsyncSessionLocal() as s:
        return list((await s.scalars(select(model))).all())


class SyntheticPlateTrack:
    def __init__(self):
        self.request = PlateTrackRequest(str(uuid.uuid4()), "ab" * 12)
        self.captured_ms = int(datetime.now(UTC).timestamp() * 1000) - 1000
        self.requests: list[PlateTrackRequest] = []
        self.pending = None

        self.frames = (
            PlateFrame("SYN", self.captured_ms - 800), PlateFrame("SYNTH01", self.captured_ms - 400),
            PlateFrame("SYNTH01", self.captured_ms - 100),
        )

    @contextmanager
    def watch_plate(self, request, prefix, wake):
        self.pending = PlateUpdate(request, prefix, ProtectEvidenceGeneration().stamp(), wake)
        try:
            yield self.pending
        finally:
            self.pending = None

    async def plate_frames(self, request: PlateTrackRequest, *, deadline: float) -> tuple[PlateFrame, ...]:
        self.requests.append(request)
        return self.frames

    def webhook(self, plate="SYN", *, gate="closed", delay_ms=0):
        trigger = {"key": "license_plate_unknown", "value": plate, "eventId": self.request.event_id,
                   "sourceEvent": {"camera": self.request.camera_id, "smartDetectTypes": ["licensePlate"]}}
        observation = UbiquitiLprAdapter().to_plate_read({
            "timestamp": self.captured_ms + delay_ms, "alarm": {"triggers": [trigger]},
        })
        return replace(read(plate, gate=gate, source=observation.source, at=observation.captured_at),
                       confidence=observation.confidence, raw_payload=observation.raw_payload,
                       candidate_registration_numbers=observation.candidate_registration_numbers)

    def delayed_frames(self):
        # Real relative frame times, synthetic registration and camera.
        times = (-647, -296, 7, 306, 512, 700, 894, 1094, 1296, 1582, 1873, 2161, 2437, 2712)
        return (PlateFrame("SYN", self.captured_ms - 989),
                *(PlateFrame("SYNTH01", self.captured_ms + offset) for offset in times))


@pytest.mark.parametrize("plate,maximum,expected", [("SYN", 6, 6), ("OTHER", 6, 2.5), ("SYN", 4, 4)])
async def test_only_possible_extensions_can_wait_for_delayed_protect_frames(h, monkeypatch, plate, maximum, expected):
    from app.services.access import plate_correction as correction

    await resident(PresenceState.PRESENT)
    track = SyntheticPlateTrack()
    first = track.webhook(plate, gate="open")
    h.runtime = replace(h.runtime, lpr_debounce_quiet_seconds=2.5, lpr_debounce_max_seconds=maximum)
    service = h.service(plate_tracks=track)
    # Advance only the correction owner's clock, never the worker, lease or database clocks.
    start = asyncio.get_running_loop().time()
    elapsed = .1
    clock = SimpleNamespace(time=lambda: start + elapsed)
    now = lambda: first.captured_at + timedelta(seconds=elapsed)
    monkeypatch.setattr(correction, "datetime", SimpleNamespace(now=lambda tz: now()))
    monkeypatch.setattr(correction, "asyncio", SimpleNamespace(
        get_running_loop=lambda: clock, timeout_at=asyncio.timeout_at))

    async def wait(ordinal, runtime, until):
        nonlocal elapsed
        assert engine.pool.checkedout() == 0
        assert until - start == pytest.approx(expected)
        elapsed = min(5.423, expected)
        if elapsed < expected:
            track.pending.observe("SYNTH01", now())

    async def frames(request, *, deadline):
        nonlocal elapsed
        track.requests.append(request)
        if len(track.requests) == 1:
            return ()
        elapsed = 5.994
        return track.delayed_frames()

    service._wait_for_plate_update = wait
    track.plate_frames = frames
    await process(service, first)
    event, = await rows(AccessEvent)
    member, = await rows(LprWindowMember)
    check = member.prepared_context["plate_check"]
    if expected == 6:
        assert check["outcome"] == "corrected" and check["websocket_recheck"]
        assert (event.registration_number, event.direction) == ("SYNTH01", AccessDirection.EXIT)
        assert event.raw_payload["best"][KNOWN_VEHICLE_PLATE_MATCH_PAYLOAD_KEY]["protect_track"]["frame_count"] == 14
        assert len(track.requests) == 2
    else:
        assert check["outcome"] == "unconfirmed" and not check["websocket_recheck"]
        assert event.decision == AccessDecision.DENIED and len(track.requests) == 1
    assert not h.gate_calls and track.pending is None


@pytest.mark.parametrize("case", ["success", "incomplete", "one_frame", "different", "gap", "no_hint", "direct"])
async def test_websocket_rechecks_only_the_pending_webhook_and_records_its_contribution(h, case):
    await resident()
    track = SyntheticPlateTrack()
    first = track.webhook()
    wake = WorkWake()
    wake.connected = True
    service = h.service(plate_tracks=track, wake=wake)
    if case == "different":
        async with AsyncSessionLocal() as session:
            session.add(VisitorPass(visitor_name="Unassigned", expected_time=first.captured_at,
                                    window_minutes=30, status=VisitorPassStatus.ACTIVE))
            await session.commit()

    def signal():
        if case == "no_hint":
            service._wake.set()  # Other work interrupts the optional wait.
        else:
            track.pending.observe("SYNTH02" if case == "different" else "SYNTH01", datetime.now(UTC))

    async def frames(request, *, deadline):
        track.requests.append(request)
        if case == "incomplete" and len(track.requests) <= 2:
            if len(track.requests) == 2:
                asyncio.get_running_loop().call_soon(signal)
            return track.frames[:2]
        if len(track.requests) == 1:
            if case == "direct":
                signal()
                return track.frames
            asyncio.get_running_loop().call_soon(signal)
            return ()
        if case == "gap":
            track.pending.stamp.cell.invalidate()
        return track.frames[:2] if case == "one_frame" else track.frames

    track.plate_frames = frames
    await process(service, first)
    assert track.pending is None
    recheck = case not in ("no_hint", "direct")
    assert track.requests == [track.request] * (1 + recheck + (case == "incomplete"))
    event, = await rows(AccessEvent)
    ingest, = await rows(LprIngestEvent)
    member, = await rows(LprWindowMember)
    assert ingest.registration_number == "SYN" and ingest.access_event_id == event.id
    assert "plate_check" not in event.raw_payload["best"]
    async with AsyncSessionLocal() as session:
        story = await activity_detail(session, event.id, admin=False)
        report = await LprTimingRecorder().diagnostics(session, limit=1)
    assert not report.observations and "evidence" not in story
    stats = report.corrections
    assert stats.webhooks_sampled == stats.checked == 1
    assert stats.websocket_rechecks == int(recheck)
    assert stats.websocket_hints == int(case != "no_hint")
    assert stats.ambiguous == int(case == "different")
    assert stats.direct_corrections == int(case == "direct")
    assisted = case in ("success", "incomplete")
    assert stats.websocket_selected == stats.websocket_corrections == int(assisted)
    if assisted:
        assert 0 <= stats.median_websocket_hint_ms <= stats.median_websocket_confirmation_ms
        assert stats.median_websocket_confirmation_ms == member.prepared_context["plate_check"]["confirmed_ms"]
    else:
        assert stats.median_websocket_confirmation_ms is None
    if assisted or case == "direct":
        assert event.registration_number == "SYNTH01" and event.decision == AccessDecision.GRANTED
        assert len(h.gate_calls) == 1 and "Later frames" in story["activity"].steps[0].text
        await process(service, track.webhook("SYNTH01", delay_ms=1000))
        assert len(h.gate_calls) == len(await rows(AccessEvent)) == len(await rows(GateCommandRecord)) == 1
    else:
        assert event.registration_number == "SYN" and event.decision == AccessDecision.DENIED
        assert not h.gate_calls and not await rows(GateCommandRecord)
        assert all(row.status == VisitorPassStatus.ACTIVE for row in await rows(VisitorPass))


async def test_exact_webhook_interrupts_the_prefix_wait_and_uses_no_extra_track(h):
    await resident()
    track = SyntheticPlateTrack()
    track.frames = ()
    wake = WorkWake()
    wake.connected = True
    service = h.service(plate_tracks=track, wake=wake)
    coordinator = await service._pipeline.acquire_coordinator()
    waiting = asyncio.Event()
    interrupted = asyncio.Event()
    original_wait = wake.wait

    async def signal_wait(*args, **kwargs):
        waiting.set()
        await original_wait(*args, **kwargs)
        interrupted.set()

    wake.wait = signal_wait
    first, exact = track.webhook(), track.webhook("SYNTH01", delay_ms=1000)
    try:
        await service.enqueue_plate_read(first, observation=first.observation)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(service._process_boundary(coordinator))
            await asyncio.wait_for(waiting.wait(), 2)
            assert engine.pool.checkedout() == 0
            await service.enqueue_plate_read(exact, observation=exact.observation)
        assert interrupted.is_set() and track.pending is None
        assert await service._process_boundary(coordinator)
    finally:
        await service._pipeline.release_coordinator(coordinator)
    event, = await rows(AccessEvent)
    assert event.registration_number == "SYNTH01" and event.decision == AccessDecision.GRANTED
    assert track.requests == [track.request] and len(h.gate_calls) == 1


async def test_real_stream_callback_and_a_subsequent_exact_webhook_share_one_decision(h):
    from app.services.unifi_protect import UnifiProtectIntegrationService
    from app.services.unifi_protect_runtime import UnifiProtectRuntime

    await resident()
    track = SyntheticPlateTrack()
    protect = UnifiProtectIntegrationService()
    protect._runtime = UnifiProtectRuntime(SimpleNamespace(), protect._evidence, protect._counters)
    protect._websocket_states = dict.fromkeys(protect._websocket_states, "connected")
    message = SimpleNamespace(
        action="update", changed_data={"modelKey": "event"}, old_obj=None,
        new_obj=SimpleNamespace(id=track.request.event_id, camera_id=track.request.camera_id,
                                model="event", smart_detect_types=["licensePlate"], license_plate="SYNTH01"),
    )

    async def frames(request, *, deadline):
        track.requests.append(request)
        if len(track.requests) == 1:
            protect._handle_websocket_message(message)
            return ()
        return track.frames

    protect.plate_frames = frames
    service = h.service(plate_tracks=protect)
    coordinator = await service._pipeline.acquire_coordinator()
    try:
        for plate_read in (track.webhook(), track.webhook("SYNTH01", delay_ms=1000)):
            await service.enqueue_plate_read(plate_read, observation=plate_read.observation)
            assert await service._process_boundary(coordinator)
            assert protect._runtime.plate_update is None
        protect._handle_websocket_message(message)
        assert not await service._process_boundary(coordinator)
    finally:
        await service._pipeline.release_coordinator(coordinator)
    event, = await rows(AccessEvent)
    assert event.raw_payload["best"][KNOWN_VEHICLE_PLATE_MATCH_PAYLOAD_KEY]["exact"]
    assert len(h.gate_calls) == len(await rows(GateCommandRecord)) == 1
    assert track.requests == [track.request, track.request]
    async with AsyncSessionLocal() as session:
        stats = (await LprTimingRecorder().diagnostics(session, 1)).corrections
    assert stats.webhooks_sampled == 2 and stats.checked == stats.websocket_corrections == 1
    assert stats.websocket_selected == 0


@pytest.mark.parametrize("accepted,verified", [(True, True), (True, False), (False, False)])
async def test_protect_partial_entry_uses_normal_admission_and_suppresses_later_exact(h, accepted, verified):
    person_id, vehicle_id = await resident()
    h.gate_accepted = accepted
    h.result_state = GateState.OPENING if verified else GateState.CLOSED
    track = SyntheticPlateTrack()
    first = track.webhook()
    await process(h.service(plate_tracks=track), first)
    event, = await rows(AccessEvent)
    ingest, = await rows(LprIngestEvent)
    assert ingest.registration_number == ingest.normalized_payload["raw_payload"]["alarm"]["triggers"][0]["value"] == "SYN"
    assert ingest.normalized_payload["candidate_registration_numbers"] == ["SYN"]
    assert ingest.access_event_id == event.id and event.occurred_at == ingest.captured_at == first.captured_at
    assert (event.registration_number, event.vehicle_id, event.person_id) == ("SYNTH01", vehicle_id, person_id)
    assert (event.decision, event.direction) == (AccessDecision.GRANTED, AccessDirection.ENTRY)
    match = event.raw_payload["best"][KNOWN_VEHICLE_PLATE_MATCH_PAYLOAD_KEY]
    assert match["detected_registration_number"] == "SYN" and match["protect_track"]["frame_count"] == 2
    assert match["outcome"] == "corrected" and not match["exact"]
    assert match["protect_track"]["event_id"] == track.request.event_id
    saga, = await rows(MovementSagaRecord)
    presence, = await rows(Presence)
    assert saga.presence_committed is verified
    assert presence.state == (PresenceState.PRESENT if verified else PresenceState.EXITED)
    assert len(h.gate_calls) == 1
    await process(h.service(plate_tracks=track), track.webhook("SYNTH01", delay_ms=1000))
    assert track.requests == [track.request]
    assert len(h.gate_calls) == len(await rows(AccessEvent)) == len(await rows(GateCommandRecord)) == 1
    assert any(row.state == MovementSagaState.SUPPRESSED for row in await rows(MovementSagaRecord))


async def test_protect_partial_at_open_gate_records_resident_departure_without_commands(h):
    person_id, vehicle_id = await resident(PresenceState.PRESENT)
    track = SyntheticPlateTrack()
    await process(h.service(plate_tracks=track), track.webhook(gate="open"))
    event, = await rows(AccessEvent)
    presence, = await rows(Presence)
    assert track.requests == [track.request]
    assert (event.registration_number, event.vehicle_id, event.person_id) == ("SYNTH01", vehicle_id, person_id)
    assert (event.decision, event.direction) == (AccessDecision.GRANTED, AccessDirection.EXIT)
    assert presence.state == PresenceState.EXITED and presence.last_event_id == event.id
    assert not h.gate_calls and not await rows(GateCommandRecord)


@pytest.mark.parametrize("case", [
    "departure", "closed", "newer", "other_camera", "conflicting", "single_vote",
    "inactive", "duplicate", "schedule", "ambiguous", "resolved", "outside", "away", "other_event",
])
async def test_late_track_reconciles_only_a_proven_original_departure(h, monkeypatch, case):
    from app.models import HistoricalAccessCandidate
    from app.services import restart_backfill as history
    from app.services.access.movement_history import latest_confirmed_movement
    from app.services.unifi_protect import UnifiProtectIntegrationService

    initial = PresenceState.EXITED if case == "away" else PresenceState.PRESENT
    person_id, vehicle_id = await resident(initial)
    track = SyntheticPlateTrack()
    # The webhook was handled live. The completed track becomes visible only
    # to the subsequent discovery pass, including the otherwise late repeats.
    first = track.webhook(gate="closed" if case == "closed" else "open")
    track.frames = ()
    live = h.service(plate_tracks=track)
    await process(live, first)
    original, = await rows(AccessEvent)
    assert original.decision == AccessDecision.DENIED
    alert, = await rows(Anomaly)
    member, = await rows(LprWindowMember)
    assert member.prepared_context["plate_check"]["outcome"] == "unconfirmed"
    async with AsyncSessionLocal() as session:
        if case == "newer":
            presence = await session.get(Presence, person_id)
            presence.last_changed_at = datetime.now(UTC)
        if case == "resolved":
            (await session.get(Anomaly, alert.id)).resolved_at = datetime.now(UTC)
        if case == "inactive":
            (await session.get(Vehicle, vehicle_id)).is_active = False
        if case == "duplicate":
            session.add(Vehicle(registration_number="SYN-TH01"))
        if case == "ambiguous":
            saved = await session.get(LprWindowMember, member.ingest_id)
            saved.prepared_context = {**saved.prepared_context, "plate_check": {"outcome": "ambiguous"}}
        await session.commit()
    if case == "schedule":
        h.runtime = replace(h.runtime, schedule_default_policy="deny")
    monkeypatch.setattr(history, "get_runtime_config", AsyncMock(return_value=h.runtime))
    service = history.MissedAccessEventBackfillService()
    webhook_ms = int(original.occurred_at.timestamp() * 1000)
    track.captured_ms = webhook_ms - (5000 if case == "outside" else 0)
    frames = track.delayed_frames()[:3]
    if case == "single_vote":
        frames = (frames[0], frames[1], frames[1])
    if case == "conflicting":
        frames += (PlateFrame("SYNTH02", webhook_ms - 50),)
    camera = "cd" * 12 if case == "other_camera" else track.request.camera_id
    event_id = str(uuid.uuid4()) if case == "other_event" else track.request.event_id
    api = SimpleNamespace(
        get_event=AsyncMock(return_value=SimpleNamespace(id=event_id, camera_id=camera)),
        api_request_obj=AsyncMock(return_value={"payload": [
            {"licensePlate": f.plate, "timestamp": f.timestamp_ms, "confidence": 92} for f in frames
        ]}),
    )
    protect = UnifiProtectIntegrationService()
    async def collect(identity):
        return await protect._event_lpr_track(api, identity)
    candidate = await service._candidate_from_protect_event(collect, {
        "id": track.request.event_id, "camera_id": camera, "smart_detect_types": ["licensePlate"],
    })
    assert candidate is not None
    payload = {**history.asdict(candidate), "captured_at": candidate.captured_at.isoformat(),
               "discovery_source": service.source, "backfill_reason": "Synthetic recovery"}
    store = service.candidate_store
    assert await store.reserve(protect_event_id=candidate.protect_event_id,
                               captured_at=candidate.captured_at, candidate=payload)
    before = len(await rows(NotificationRun))
    claim = await store.claim()
    assert await service._process_candidate(claim) is (case == "departure")
    assert await store.claim() is None
    assert len(await rows(NotificationRun)) == before
    assert not h.gate_calls and not await rows(GateCommandRecord) and not await rows(AccessDeviceCommandRecord)
    saved = next(row for row in await rows(HistoricalAccessCandidate) if row.id == claim.id)
    events = {row.id: row for row in await rows(AccessEvent)}
    assert events[original.id].registration_number == "SYN" and events[original.id].decision == AccessDecision.DENIED
    presence, = await rows(Presence)
    alert, = await rows(Anomaly)
    async with AsyncSessionLocal() as session:
        review = await activity_detail(session, original.id, admin=False)
        identified = case in {"departure", "closed", "newer", "away", "schedule"}
        assert ("confirmed SYNTH01 after the decision" in review["activity"].steps[0].text) == identified
        assert "evidence" not in review
    if case != "departure":
        assert saved.state == "skipped" and len(events) == 1 and presence.state == initial
        assert bool(alert.resolved_at) == (case == "resolved")
        return
    corrected = events[claim.event_id]
    assert saved.state == "completed" and len(events) == 2
    assert corrected.occurred_at == original.occurred_at and corrected.direction == AccessDirection.EXIT
    assert corrected.raw_payload["corrects_access_event_id"] == str(original.id)
    assert alert.resolved_at and presence.last_event_id == corrected.id and presence.state == PresenceState.EXITED
    saga = next(row for row in await rows(MovementSagaRecord) if row.access_event_id == corrected.id)
    assert saga.admission_status == "historical" and saga.presence_committed and not saga.gate_command_required
    async with AsyncSessionLocal() as session:
        story = await activity_detail(session, corrected.id, admin=False)
        assert "Later frames" in story["activity"].steps[0].text
        assert any("updated to away" in step.text for step in story["activity"].steps)
        # The prior live entry would otherwise cause spurious missed-exit recovery.
        session.add(AccessEvent(person_id=person_id, vehicle_id=vehicle_id, source="ubiquiti",
            registration_number="SYNTH01", occurred_at=original.occurred_at - timedelta(hours=1),
            direction=AccessDirection.ENTRY, decision=AccessDecision.GRANTED, confidence=1))
        await session.flush()
        latest = await latest_confirmed_movement(session, person=await session.get(Person, person_id),
            vehicle=await session.get(Vehicle, vehicle_id), before=datetime.now(UTC), include_person_history=False)
        assert latest.id == corrected.id
        audit = await session.scalar(select(AuditLog).where(AuditLog.action == history.PLATE_CORRECTION_ACTION))
        audit.outcome = "failed"
        await session.flush()
        latest = await latest_confirmed_movement(session, person=await session.get(Person, person_id),
            vehicle=await session.get(Vehicle, vehicle_id), before=datetime.now(UTC), include_person_history=False)
        assert latest.direction == AccessDirection.ENTRY


async def test_protect_correction_survives_wait_for_an_earlier_resident_check(h):
    person_id, vehicle_id = await resident()
    async with claimed_window(read()) as (_, earlier):
        async with AsyncSessionLocal() as session:
            await park_in_session(session, earlier, owner_id=person_id, vehicle_id=vehicle_id, phone_epoch=None)
            await session.commit()
    track = SyntheticPlateTrack()
    service = h.service(plate_tracks=track)
    service._recovery_evidence.discover()
    await process(service, track.webhook())
    async with AsyncSessionLocal() as session:
        pending = await session.scalar(select(LprDebounceWindow).where(
            LprDebounceWindow.wait_for_recovery == earlier.window_id))
        assert pending is not None and pending.state == "open"
        stored = await h.service()._windows.load_in_session(session, pending.id)
        assert stored.best_read.registration_number == "SYNTH01"
        match = stored.best_read.raw_payload[KNOWN_VEHICLE_PLATE_MATCH_PAYLOAD_KEY]
        assert match["detected_registration_number"] == "SYN"
    assert track.requests == [track.request]
    assert not h.gate_calls and not await rows(AccessEvent)


@pytest.mark.parametrize("case", ["unavailable", "near_match", "conflict", "duplicate_identity"])
async def test_unresolved_protect_evidence_cannot_supply_entry_authority(h, case):
    await resident()
    track = SyntheticPlateTrack()
    first = track.webhook()
    if case == "unavailable":
        track.frames = ()
    elif case == "near_match":
        # This full OCR would fuzzily match SYNTH01. A second guess is forbidden.
        track.frames = (track.frames[0], *(replace(f, plate="SYNTH02") for f in track.frames[1:]))
    else:
        async with AsyncSessionLocal() as session:
            session.add(VisitorPass(visitor_name="Unassigned", expected_time=first.captured_at,
                                    window_minutes=30, status=VisitorPassStatus.ACTIVE))
            if case == "conflict":
                track.frames += (PlateFrame("SYNTH02", track.captured_ms),)
            else:
                session.add(Vehicle(registration_number="SYN-TH01", is_active=False))
            await session.commit()
    await process(h.service(plate_tracks=track), first)
    assert track.requests == [track.request]
    event, = await rows(AccessEvent)
    presence, = await rows(Presence)
    assert event.registration_number == "SYN" and event.decision == AccessDecision.DENIED
    assert event.vehicle_id is None and presence.state == PresenceState.EXITED
    assert all(row.status == VisitorPassStatus.ACTIVE for row in await rows(VisitorPass))
    assert not h.gate_calls and not await rows(GateCommandRecord)


@pytest.mark.parametrize("case", ["schedule", "inactive", "exact", "visitor"])
async def test_protect_track_preserves_denials_and_existing_plate_authority(h, case):
    _, vehicle_id = await resident()
    track = SyntheticPlateTrack()
    first = track.webhook("SYNTH01" if case == "exact" else "SYN")
    if case == "schedule":
        h.runtime = replace(h.runtime, schedule_default_policy="deny")
    if case in ("inactive", "visitor"):
        async with AsyncSessionLocal() as session:
            if case == "inactive":
                vehicle = await session.get(Vehicle, vehicle_id)
                vehicle.is_active = False
            session.add(VisitorPass(visitor_name="Visitor", number_plate="SYN" if case == "visitor" else None,
                                    expected_time=first.captured_at, window_minutes=30, status=VisitorPassStatus.ACTIVE))
            await session.commit()
    await process(h.service(plate_tracks=track), first)
    event, = await rows(AccessEvent)
    presence, = await rows(Presence)
    if case in ("exact", "visitor"):
        assert not track.requests and event.registration_number == first.registration_number
        assert event.decision == AccessDecision.GRANTED and len(h.gate_calls) == 1
        if case == "visitor":
            visitor, = await rows(VisitorPass)
            assert event.vehicle_id is None and visitor.arrival_event_id == event.id
            assert presence.state == PresenceState.EXITED
        else:
            assert event.vehicle_id == vehicle_id and presence.state == PresenceState.PRESENT
    else:
        assert track.requests == [track.request] and event.registration_number == "SYNTH01"
        assert event.decision == AccessDecision.DENIED and presence.state == PresenceState.EXITED
        assert not h.gate_calls and not await rows(GateCommandRecord)
        assert all(row.status == VisitorPassStatus.ACTIVE for row in await rows(VisitorPass))


@pytest.mark.parametrize('accepted,verified', [(True,True),(False,False),(True,False)])
async def test_arrival_persists_decision_before_gate_and_presence_after_outcome(h, accepted, verified):
    person_id, _ = await resident(); h.gate_accepted=accepted; h.result_state=GateState.OPENING if verified else GateState.CLOSED
    await process(h.service(), read())
    event, = await rows(AccessEvent); saga, = await rows(MovementSagaRecord); ingest, = await rows(LprIngestEvent); presence, = await rows(Presence); command, = await rows(GateCommandRecord)
    assert event.decision == AccessDecision.GRANTED and event.direction == AccessDirection.ENTRY
    assert ingest.status == 'succeeded' and ingest.access_event_id == event.id and ingest.movement_saga_id == saga.id
    assert saga.access_event_id == event.id and command.movement_saga_id == saga.id
    assert presence.person_id == person_id
    assert presence.state == (PresenceState.PRESENT if verified else PresenceState.EXITED)
    assert saga.presence_committed is verified
    async with AsyncSessionLocal() as session:
        story = await activity_detail(session, event.id, admin=False)
    steps = {step.kind: step for step in story["activity"].steps}
    assert "evidence" not in story and "notification" not in steps
    assert steps["gate"].tone == ("confirmed" if verified else "pending" if accepted else "failure")
    assert ("updated to inside" in steps["presence"].text) is verified
    assert ("arrived" in story["activity"].title) is verified
    issues = [item for item in await rows(Anomaly) if item.anomaly_type.value == "operational"]
    assert len(issues) == int(not accepted)
    if issues:
        assert "rejected" in issues[0].message and issues[0].event_id == event.id
    assert saga.state == (MovementSagaState.COMPLETED if verified else MovementSagaState.RECONCILIATION_REQUIRED if accepted else MovementSagaState.FAILED)
    assert len(h.gate_calls) == 1
    assert len(await rows(HaPresenceDesired)) == int(verified)
    # Every classified observation owns durable suppression state, including rejection.
    assert len(await rows(MovementSessionRecord)) == 1
    assert any(a.action=='gate.open.automatic' for a in await rows(AuditLog))


async def test_unknown_denial_commits_and_durable_ingest_replay_never_opens_hardware(h):
    service=h.service(); plate_read=read('ZZSYN99')
    await process(service, plate_read)
    await process(h.service(), plate_read)
    event, = await rows(AccessEvent); saga, = await rows(MovementSagaRecord); ingest, = await rows(LprIngestEvent)
    assert event.decision == AccessDecision.DENIED and event.direction == AccessDirection.DENIED
    assert saga.state == MovementSagaState.COMPLETED and not saga.gate_command_required
    assert ingest.status == 'succeeded' and ingest.access_event_id == event.id
    assert not await rows(Presence) and not await rows(GateCommandRecord) and not h.gate_calls
    anomaly, = await rows(Anomaly); assert anomaly.event_id == event.id
    notification, = await rows(NotificationRun); assert notification.recovery_version==1 and notification.status=='queued'


async def test_departure_persists_presence_without_hardware_or_dvla(h):
    await resident(PresenceState.PRESENT)
    await process(h.service(), read(gate='closing'))
    event, = await rows(AccessEvent); presence, = await rows(Presence)
    assert event.direction==AccessDirection.EXIT and presence.state==PresenceState.EXITED and presence.last_event_id==event.id
    async with AsyncSessionLocal() as session:
        detail = await activity_detail(session, event.id, admin=True)
        assert "departed" in detail["activity"].title
        assert any("updated to away" in step.text for step in detail["activity"].steps)
    assert not h.gate_calls and not await rows(GateCommandRecord) and 'vehicle_job' not in h.enrichment_calls


async def test_gate_already_open_arrival_records_verified_no_send_receipt_and_presence(h):
    await resident()
    h.physical_state = GateState.OPEN
    await process(h.service(), read(gate='open'))
    event, = await rows(AccessEvent); presence, = await rows(Presence); saga, = await rows(MovementSagaRecord)
    assert event.direction==AccessDirection.ENTRY and presence.state==PresenceState.PRESENT
    assert saga.state==MovementSagaState.COMPLETED and saga.admission_status == "verified"
    assert not h.gate_calls
    command, = await rows(GateCommandRecord)
    child, = await rows(AccessDeviceCommandRecord)
    assert command.command_metadata["automatic_entry_precondition"]["mode"] == "observe_only"
    assert child.state == "verified" and child.attempted_at is None and child.provider_receipts == []
    assert child.verification_evidence["state"] == "open"
    assert any(a.action=='gate.open.automatic' for a in await rows(AuditLog))
    async with AsyncSessionLocal() as session:
        detail = await activity_detail(session, event.id, admin=False)
    gate = next(step for step in detail["activity"].steps if step.kind == "gate")
    assert gate.tone == "confirmed" and "already open" in gate.text


async def test_denied_schedule_never_changes_presence_or_commands(h):
    await resident(); h.runtime=replace(h.runtime,schedule_default_policy='deny')
    await process(h.service(), read())
    event, = await rows(AccessEvent); presence, = await rows(Presence)
    assert event.decision==AccessDecision.DENIED and presence.state==PresenceState.EXITED
    assert not h.gate_calls and not await rows(GateCommandRecord)


async def test_exact_session_suppression_is_durable_across_service_instances(h):
    await resident(); first=read()
    await process(h.service(),first)
    await complete_optional(h)
    await process(h.service(),read(at=first.captured_at+timedelta(seconds=1)))
    assert len(await rows(AccessEvent))==1 and len(h.gate_calls)==1
    sagas=await rows(MovementSagaRecord); suppressed=[s for s in sagas if s.state==MovementSagaState.SUPPRESSED]
    assert len(suppressed)==1 and suppressed[0].decision_payload['suppression_reason']
    assert all(r.status=='succeeded' for r in await rows(LprIngestEvent))


async def test_visitor_arrival_and_departure_keep_pass_links_and_audit(h):
    first=read('VISIT01')
    async with AsyncSessionLocal() as s:
        visitor=VisitorPass(visitor_name='Synthetic visitor', expected_time=first.captured_at, status=VisitorPassStatus.ACTIVE, window_minutes=30)
        s.add(visitor)
        s.add(AccessEvent(registration_number='VISIT01', direction=AccessDirection.EXIT,
            decision=AccessDecision.GRANTED, occurred_at=first.captured_at-timedelta(hours=2, minutes=20),
            confidence=1, source='synthetic-prior-visit', raw_payload={}))
        await s.commit(); identity=visitor.id
    await process(h.service(),first)
    await complete_optional(h)
    await process(h.service(),read('VISIT01',gate='closing',at=first.captured_at+timedelta(minutes=5)))
    async with AsyncSessionLocal() as s:
        visitor=await s.get(VisitorPass,identity)
        assert visitor.status==VisitorPassStatus.USED and visitor.number_plate=='VISIT01'
        assert visitor.arrival_event_id and visitor.departure_event_id and visitor.duration_on_site_seconds==300
        assert visitor.vehicle_make is None and visitor.vehicle_colour=='Blue'  # Provider data arrives through its worker.
    assert len(await rows(AccessEvent))==3 and len(h.gate_calls)==1 and not await rows(Presence)
    arrivals = [notice for notice in await rows(NotificationRun)
                if notice.trigger_event in {'visitor_pass_used', 'visitor_pass_vehicle_arrived'}]
    assert len(arrivals) == 2
    assert all(notice.context['facts']['vehicle_time_away_seconds'] == '8400.0' for notice in arrivals)
    exits = [notice for notice in await rows(NotificationRun) if notice.trigger_event == 'visitor_pass_vehicle_exited']
    assert len(exits) == 1 and 'vehicle_time_away_seconds' not in exits[0].context['facts']
    assert {'visitor_pass.reserved','visitor_pass.reservation_settled','visitor_pass.arrival_linked','visitor_pass.departure_linked'} <= {a.action for a in await rows(AuditLog)}


async def test_unverified_arrival_reconciles_presence_without_repeating_command(h):
    await resident(); h.result_state=GateState.CLOSED
    await process(h.service(), read())
    await h.record_open_observation()
    service=reconciliation.MovementReconciliationService()
    assert await service.reconcile_once()==1
    assert await service.reconcile_once()==0
    presence, = await rows(Presence); saga, = await rows(MovementSagaRecord)
    assert presence.state==PresenceState.PRESENT and saga.presence_committed and not saga.reconciliation_required
    assert len(h.gate_calls)==1
    child, = await rows(AccessDeviceCommandRecord)
    assert child.state == "verified" and child.provider_receipts[-1]["state"] == "unknown"
    async with AsyncSessionLocal() as session:
        family = await activity_detail(session, saga.access_event_id, admin=False)
        admin = await activity_detail(session, saga.access_event_id, admin=True)
    assert family["outcome"] == "confirmed" and "evidence" not in family
    for detail in (family, admin):
        steps = {step.kind: step for step in detail["activity"].steps}
        assert steps["gate"].tone == "information" and "later" in steps["gate"].text
        assert "couldn’t confirm" in steps["gate"].text
        assert "No automatic garage command" in steps["garage"].text
        assert steps["presence"].tone == "confirmed"
    records = {r.kind: r.value for r in admin["evidence"]}
    assert records["gate"] == records["target"] == "accepted · observed later"


@pytest.mark.parametrize('cancelled', [False, True])
async def test_core_failure_rolls_back_visitor_claim_and_all_effects(h, monkeypatch, cancelled):
    from app.services.access.execution import AccessExecution
    at = datetime.now(UTC)
    async with AsyncSessionLocal() as s:
        visitor = VisitorPass(visitor_name='Synthetic rollback visitor', expected_time=at,
                              status=VisitorPassStatus.ACTIVE, pass_type=VisitorPassType.ONE_TIME,
                              window_minutes=60)
        s.add(visitor); await s.commit()
    async def fail(*args, **kwargs):
        if cancelled: raise asyncio.CancelledError()
        raise RuntimeError('Synthetic transaction failure')
    monkeypatch.setattr(AccessExecution, '_build_anomalies', fail)
    with pytest.raises(asyncio.CancelledError if cancelled else RuntimeError):
        await process(h.service(), read('ROLL01', at=at))
    visitor, = await rows(VisitorPass)
    assert visitor.status == VisitorPassStatus.ACTIVE
    assert visitor.number_plate is None and visitor.arrival_event_id is None
    for model in (AccessEvent, MovementSagaRecord, MovementSessionRecord, GateCommandRecord, AccessDeviceCommandRecord, VisitorPassReservationRecord, AuditLog, Presence, NotificationRun):
        assert not await rows(model)
    assert not h.gate_calls and not h.enrichment_calls and not h.presence_effects


@pytest.mark.parametrize('cancelled', [False, True])
async def test_post_command_failure_leaves_durable_outcome_for_reconciliation(h, monkeypatch, cancelled):
    from app.services.access import execution as execution_owner
    await resident()
    real_finalize = execution_owner.finalize_in_session
    async def fail(*args, **kwargs):
        if not kwargs.get('gate_command_id'):
            return await real_finalize(*args, **kwargs)
        if cancelled: raise asyncio.CancelledError()
        raise RuntimeError('Synthetic outcome persistence failure')
    with monkeypatch.context() as m:
        m.setattr(execution_owner, 'finalize_in_session', fail)
        with pytest.raises(asyncio.CancelledError if cancelled else RuntimeError):
            await process(h.service(), read())
    command, = await rows(GateCommandRecord); saga, = await rows(MovementSagaRecord)
    assert command.accepted and saga.admission_status == 'pending' and not saga.presence_committed
    assert not h.enrichment_calls and len(h.gate_calls) == 1
    service = reconciliation.MovementReconciliationService()
    await service.reconcile_once()
    saga, = await rows(MovementSagaRecord); presence, = await rows(Presence)
    assert saga.state == MovementSagaState.COMPLETED and saga.presence_committed
    assert presence.state == PresenceState.PRESENT and len(h.gate_calls) == 1


async def test_same_read_concurrent_and_repeated_finalizers_create_one_event_and_command(h):
    await resident(); plate_read = read()
    await asyncio.gather(process(h.service(), plate_read), process(h.service(), plate_read))
    await process(h.service(), plate_read)
    for model in (AccessEvent, MovementSagaRecord, MovementSessionRecord, GateCommandRecord):
        assert len(await rows(model)) == 1
    assert len(h.gate_calls) == 1


async def test_completion_runs_after_durable_outcome_and_preserves_concurrent_event_fields(h):
    await resident()
    await process(h.service(), read())
    event, = await rows(AccessEvent)
    async with AsyncSessionLocal() as session:
        persisted = await session.get(AccessEvent, event.id)
        saga = await session.scalar(select(MovementSagaRecord))
        presence = await session.scalar(select(Presence))
        assert saga.state == MovementSagaState.COMPLETED and presence.last_event_id == event.id
        persisted.raw_payload = {**persisted.raw_payload, 'concurrent_owner': {'retained': True}}
        await session.commit()
    assert not h.enrichment_calls
    await complete_optional(h)
    event, = await rows(AccessEvent)
    assert event.raw_payload['concurrent_owner'] == {'retained': True}
    assert event.raw_payload['vehicle_visual_detection']['observed_vehicle_color'] == 'Blue'
    assert event.raw_payload['movement_saga']['presence_committed']
    assert event.resource_revision > 1
    assert all(work.state in {'succeeded', 'skipped'} for work in await rows(AccessCompletionWork))


async def test_blocked_optional_completion_allows_next_core_decision_and_cancellation_never_replays(h, monkeypatch):
    await resident()
    arrival = read()
    await process(h.service(), arrival)
    entered, release = asyncio.Event(), asyncio.Event()
    async def visual(*args, **kwargs):
        entered.set()
        await release.wait()
        return None
    monkeypatch.setattr(h, 'visual', visual)
    task = asyncio.create_task(complete_optional(h))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        departure = read(gate='closing', at=arrival.captured_at + timedelta(minutes=5))
        await asyncio.wait_for(process(h.service(), departure), 5)
        events = await rows(AccessEvent)
        assert len(events) == 2 and any(event.direction == AccessDirection.EXIT for event in events)
        assert len(h.gate_calls) == 1 and not task.done()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await process(h.service(), arrival)
        assert len(await rows(AccessEvent)) == 2 and len(h.gate_calls) == 1
        assert any(row.trigger_event == 'authorized_entry' for row in await rows(NotificationRun))
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_ocr_variant_suppression_is_durable_across_services(h):
    await resident(); at = datetime.now(UTC)
    await process(h.service(), read(at=at))
    variant = read('SYNTHO1', gate='opening', at=at+timedelta(seconds=1))
    await process(h.service(), variant)
    assert len(await rows(AccessEvent)) == 1 and len(h.gate_calls) == 1
    ingest_rows = await rows(LprIngestEvent)
    assert all(r.status == 'succeeded' for r in ingest_rows)
    assert len(ingest_rows) == 2
    assert any(r.state == MovementSagaState.SUPPRESSED for r in await rows(MovementSagaRecord))


async def prepare_external_arrival(h, monkeypatch, plate):
    first = read(plate, cameraId='synthetic-external-camera')
    await process(h.service(), first)
    denied, = await rows(AccessEvent)
    assert denied.decision == AccessDecision.DENIED
    tracker = VehiclePresenceTracker()
    monkeypatch.setattr(movement_sessions_owner, 'get_vehicle_presence_tracker', lambda: tracker)
    observed_at = first.captured_at + timedelta(seconds=10)
    assert await tracker.record_unifi_realtime_payload(
        {'camera': {'id': 'synthetic-external-camera', 'name': 'Synthetic external camera',
                    'detections': {'active': ['vehicle']}}}, received_at=observed_at) == 1
    return h.service(), read(plate, gate='open', at=observed_at, cameraId='synthetic-external-camera')


async def test_external_admission_and_departure_link_without_unknown_hardware(h, monkeypatch):
    service, arrival_read = await prepare_external_arrival(h, monkeypatch, 'EXT99')
    await process(service, arrival_read)
    arrivals = [event for event in await rows(AccessEvent) if event.direction == AccessDirection.ENTRY]
    arrival, = arrivals
    assert arrival.decision == AccessDecision.GRANTED
    assert arrival.raw_payload[EXTERNAL_ADMISSION_PAYLOAD_KEY]['source'] == 'lpr_open_gate_read'
    arrived_session, = [row for row in await rows(MovementSessionRecord) if row.access_event_id == arrival.id]
    # Canonical intake carries only the explicit observation. The production
    # persisted-session matcher must reconstruct external departure itself.
    departure_read = read('EXT99', gate='closing', at=arrival_read.captured_at+timedelta(minutes=5))
    assert EXTERNAL_ADMISSION_PAYLOAD_KEY not in departure_read.raw_payload
    await process(h.service(), departure_read)
    events = await rows(AccessEvent)
    departure, = [event for event in events if event.direction == AccessDirection.EXIT]
    assert departure.raw_payload[EXTERNAL_ADMISSION_PAYLOAD_KEY]['external_admission_movement_session_id'] == str(arrived_session.id)
    assert sorted((e.direction.value, e.decision.value) for e in events) == [('denied','denied'),('entry','granted'),('exit','granted')]
    assert len(await rows(Anomaly)) == 2 and not h.gate_calls and not await rows(Presence)
    assert len(await rows(MovementSessionRecord)) == 3 and not await rows(GateCommandRecord)


async def test_external_arrival_cannot_command_hardware_even_with_closed_gate_evidence(h, monkeypatch):
    service, arrival_read = await prepare_external_arrival(h, monkeypatch, 'EXTNEW')
    canonical = await service._read_with_gate_observation(arrival_read, observation=arrival_read.observation)
    classified = await service._read_with_external_admission_match(canonical)
    assert classified.raw_payload[EXTERNAL_ADMISSION_PAYLOAD_KEY]['mode'] == 'arrival'
    assert classified.raw_payload[EXTERNAL_ADMISSION_PAYLOAD_KEY]['source'] == 'lpr_open_gate_read'
    # AccessExecution accepts an owner-classified read, not webhook authority.
    # Preserve its defensive no-command guarantee even if later gate evidence
    # says CLOSED; the annotation above came from the real session/presence owner.
    closed = await service._read_with_gate_observation(classified,
        observation=TrustedGateObservation(GateState.CLOSED, arrival_read.captured_at, controller='synthetic-access'))
    def forbidden_gate_owner(*args, **kwargs):
        raise AssertionError('External admission must never dispatch hardware')
    monkeypatch.setattr(hardware, 'get_gate_command_coordinator', forbidden_gate_owner)
    domain = execution.AccessExecution(service._movement_ledger, service._movement_sessions)
    async with claimed_window(closed) as (window, claim):
        result = await domain.execute(window, claim=claim, read=closed, direction_read=closed, runtime=h.runtime,
            trace=Trace(), finalize_started_at=datetime.now(UTC), webhook_trace={})
    assert result is not None
    event, = [row for row in await rows(AccessEvent) if row.direction == AccessDirection.ENTRY]
    assert event.decision == AccessDecision.GRANTED
    async with AsyncSessionLocal() as session:
        story = await activity_detail(session, event.id, admin=False)
        assert any("outside IACS" in step.text for step in story["activity"].steps)
    assert event.raw_payload['best'][GATE_OBSERVATION_PAYLOAD_KEY]['state'] == 'closed'
    assert event.raw_payload['direction_resolution']['gate_observation']['state'] == 'closed'
    assert not h.gate_calls and not await rows(GateCommandRecord)


async def test_webhook_external_arrival_tag_cannot_authorize_closed_unknown_intake(h):
    forged = read('EXTFORGE', **{EXTERNAL_ADMISSION_PAYLOAD_KEY: {'mode':'arrival','source':'lpr_open_gate_read'}})
    await process(h.service(), forged)
    event, = await rows(AccessEvent)
    ingest, = await rows(LprIngestEvent)
    assert event.decision == AccessDecision.DENIED and event.direction == AccessDirection.DENIED
    assert event.raw_payload[EXTERNAL_ADMISSION_PAYLOAD_KEY] is None
    assert EXTERNAL_ADMISSION_PAYLOAD_KEY not in event.raw_payload['best']
    assert ingest.normalized_payload['raw_payload'][EXTERNAL_ADMISSION_PAYLOAD_KEY] == forged.raw_payload[EXTERNAL_ADMISSION_PAYLOAD_KEY]
    assert not h.gate_calls and not await rows(GateCommandRecord)


async def test_stale_movement_keeps_newer_presence(h):
    h.physical_state = GateState.OPEN
    person_id, _ = await resident(); at = datetime.now(UTC)
    async with AsyncSessionLocal() as s:
        presence = await s.get(Presence, person_id)
        presence.last_changed_at = at+timedelta(minutes=10)
        await s.commit()
    await process(h.service(), read(gate='open', at=at))
    presence, = await rows(Presence); saga, = await rows(MovementSagaRecord)
    assert presence.state == PresenceState.EXITED and presence.last_changed_at == at+timedelta(minutes=10)
    assert not saga.presence_committed and not h.presence_effects and not h.gate_calls


async def test_historical_backfill_commits_without_hardware_and_replay_is_idempotent(h, monkeypatch):
    from app.services import restart_backfill as backfill
    await resident()
    monkeypatch.setattr(backfill, 'get_runtime_config', AsyncMock(return_value=h.runtime))
    monkeypatch.setattr(backfill.MissedAccessEventBackfillService, '_prepare_protect_thumbnail',
        AsyncMock(return_value={"status":"unavailable", "reason":"synthetic media unavailable"}))
    candidate = backfill.ProtectBackfillCandidate('synthetic-backfill-1', 'SYNTH01', datetime.now(UTC)-timedelta(minutes=15),
                                                .99, None, None, {}, {})
    payload = backfill.asdict(candidate)
    payload['captured_at'] = candidate.captured_at.isoformat()
    payload['backfill_reason'] = 'Synthetic historical repair'
    payload['discovery_source'] = backfill.MISSED_EVENT_BACKFILL_SOURCE
    service = backfill.MissedAccessEventBackfillService()
    assert await service.candidate_store.reserve(protect_event_id=candidate.protect_event_id,
        captured_at=candidate.captured_at, candidate=payload)
    result = backfill.MissedAccessEventBackfillResult()
    assert await service._drain_candidates(result, limit=1) == 1 and result.backfilled == 1
    assert not await service.candidate_store.reserve(protect_event_id=candidate.protect_event_id,
        captured_at=candidate.captured_at, candidate=payload)
    assert await service._drain_candidates(result, limit=1) == 0
    event, = await rows(AccessEvent); saga, = await rows(MovementSagaRecord)
    assert 'backfill' in event.source and saga.state == MovementSagaState.COMPLETED
    assert not saga.gate_command_required and not await rows(GateCommandRecord) and not h.gate_calls
    assert any(a.action == 'access_event.restart_backfilled' for a in await rows(AuditLog))
    # Exercise the actual public consumers of the committed historical event.
    from fastapi import FastAPI
    import httpx
    from app.api.dependencies import current_user
    from app.api.v1.events import router
    from app.services.access.publication import AccessPublicationStore
    app = FastAPI(); app.include_router(router, prefix='/api/v1')
    app.dependency_overrides[current_user] = lambda: SimpleNamespace(id=uuid.uuid4(), role="standard")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://synthetic') as client:
        detail = await client.get(f'/api/v1/events/{event.id}')
        listed = await client.get('/api/v1/events', params={'limit':1})
    assert detail.status_code == listed.status_code == 200
    details = detail.json()
    assert any("camera history" in step["text"] for step in details.pop("activity")["steps"])
    assert details == listed.json()[0]
    assert detail.json()['resource_revision'] == 1
    assert detail.json()['movement_saga'] is None and detail.json()['outcome'] == 'historical'
    publications = AccessPublicationStore(); claim = await publications.claim()
    message = await publications.load_message(claim)
    assert message.event_type == 'access_event.finalized' and message.revision == 1
    assert message.payload['access_event_id'] == str(event.id)
    assert message.payload['movement_saga']['id'] == str(saga.id)


async def test_all_simulation_scenarios_use_extracted_fakes_and_persist(h):
    from test_support.access_scenarios import (
        SCENARIO_IDS,
        SIMULATION_SOURCE,
        FullAccessFlowRequest,
        issue_isolated_full_access_flow_capability,
        run_full_access_flow,
    )

    sentinel_at = datetime.now(UTC)
    sentinel_saga_id = uuid.uuid4()
    sentinel_session_id = uuid.uuid4()
    async with AsyncSessionLocal() as session:
        session.add_all(
            [
                MovementSagaRecord(
                    id=sentinel_saga_id,
                    idempotency_key=f'simulation-cleanup-sentinel-saga:{uuid.uuid4().hex}',
                    source=SIMULATION_SOURCE,
                    state=MovementSagaState.OBSERVED,
                    occurred_at=sentinel_at,
                ),
                MovementSessionRecord(
                    id=sentinel_session_id,
                    session_key=f'simulation-cleanup-sentinel-session:{uuid.uuid4().hex}',
                    source=SIMULATION_SOURCE,
                    registration_number='SENTINEL',
                    normalized_registration_number='SENTINEL',
                    direction=AccessDirection.DENIED,
                    decision=AccessDecision.DENIED,
                    started_at=sentinel_at,
                    last_seen_at=sentinel_at,
                ),
            ]
        )
        await session.commit()

    capability = issue_isolated_full_access_flow_capability()
    report = await run_full_access_flow(FullAccessFlowRequest(cleanup=True), capability=capability)
    assert report.status == 'passed', [(i.code, i.scenario_id, i.step_id, i.observed) for i in report.issues]
    assert report.summary.scenarios == 7 and report.summary.simulated_gate_actions > 0
    assert tuple(result.scenario_id for result in report.scenarios) == SCENARIO_IDS
    assert all(result.status == 'passed' for result in report.scenarios)
    assert not h.gate_calls and not h.enrichment_calls
    assert not await rows(GateCommandRecord)
    assert not await rows(AccessDeviceCommandRecord)
    assert not await rows(NotificationRun)
    assert [row.id for row in await rows(MovementSagaRecord)] == [sentinel_saga_id]
    assert [row.id for row in await rows(MovementSessionRecord)] == [sentinel_session_id]
    assert not await rows(LprIngestEvent)
    assert not await rows(LprDebounceWindow)
    assert not await rows(LprWindowMember)


@pytest.mark.parametrize("gate_accepted,garage_allowed,late", [
    (True, True, False), (True, False, False), (False, True, False), (True, True, True),
])
async def test_assigned_garage_uses_device_owner_after_verified_gate_and_schedule(h, gate_accepted, garage_allowed, late):
    person_id, _ = await resident()
    h.gate_accepted = gate_accepted
    provider_calls = []
    garage_state = GateState.CLOSED

    async def observe(binding, *, runtime_config=None):
        return AccessDeviceStateObservation(garage_state, datetime.now(UTC))

    async def command(binding, action, reason, *, runtime_config=None):
        nonlocal garage_state
        async with AsyncSessionLocal() as session:
            gate = await session.scalar(select(GateCommandRecord))
            assert gate.command_metadata["admission_verified"] is True
            assert (await session.get(Presence, person_id)).state == PresenceState.PRESENT
            assert (await session.get(MovementSagaRecord, gate.movement_saga_id)).admission_status == "verified"
            child = await session.scalar(select(AccessDeviceCommandRecord).where(
                AccessDeviceCommandRecord.gate_command_id.is_(None)))
            assert child.state == "attempting"
        provider_calls.append((binding.external_id, action))
        garage_state = GateState.CLOSED if late else GateState.OPENING
        return AccessDeviceCommandResult(True, garage_state, 'Synthetic garage',
            provider='home_assistant', external_id=binding.external_id, delivery=CommandDelivery.ACCEPTED)

    h.garage_provider = SimpleNamespace(command_cover=command, observe_state=observe)
    async with AsyncSessionLocal() as session:
        person = await session.get(Person, person_id)
        person.garage_door_entity_ids = ['synthetic-garage']
        garage = AccessDevice(key='synthetic-garage', name='Synthetic garage', kind='garage_door')
        garage.provider_bindings = [AccessDeviceProviderBinding(provider='home_assistant', external_id='cover.synthetic_garage', enabled=True)]
        if not garage_allowed:
            # A real garage-only closed schedule must not alter the resident or gate policy.
            garage.schedule = Schedule(name=f'Synthetic denied garage {uuid.uuid4()}', time_blocks={})
        session.add(garage)
        await session.commit()
    await process(h.service(), read())
    assert len(provider_calls) == int(gate_accepted and garage_allowed)
    garage_audits = [a for a in await rows(AuditLog) if a.action == 'garage_door.open.automatic']
    assert len(garage_audits) == int(gate_accepted)
    if garage_audits:
        # Schedule refusal is definite no-send, distinct from a provider rejection.
        assert garage_audits[0].outcome == ('accepted' if garage_allowed else 'not_sent')
    direct = [row for row in await rows(AccessDeviceCommandRecord) if row.gate_command_id is None]
    assert len(direct) == int(gate_accepted)
    if direct:
        if late:
            assert direct[0].state == "accepted"
            direct[0] = await AccessDeviceCommandJournal().reconcile_observation(
                direct[0].id, binding_fingerprint=direct[0].binding_fingerprint,
                observation={"provider": "home_assistant", "state": "open", "observed_at": datetime.now(UTC)},
            )
        assert direct[0].state == ('verified' if garage_allowed else 'not_sent')
        assert bool(direct[0].provider_receipts) is garage_allowed
        assert direct[0].reason_code == (None if garage_allowed else "outside_schedule")
        event, = await rows(AccessEvent)
        async with AsyncSessionLocal() as session:
            detail = await activity_detail(session, event.id, admin=True)
        steps = {step.kind: step for step in detail["activity"].steps}
        assert steps["gate"].tone == "confirmed"
        assert ("schedule" in steps["garage"].text) is (not garage_allowed)
        assert steps["garage"].tone == ("confirmed" if garage_allowed and not late else "information")
        assert ("later" in steps["garage"].text) is late
        assert any(record.id == direct[0].id for record in detail["evidence"])
        assert not [item for item in await rows(Anomaly) if item.anomaly_type.value == "operational"]
        if not garage_allowed:
            assert not [run for run in await rows(NotificationRun) if run.trigger_event == "garage_door_open_failed"]
            # An old receipt still has the schedule wording but no authoritative reason.
            async with AsyncSessionLocal() as session:
                record = await session.get(AccessDeviceCommandRecord, direct[0].id)
                record.reason_code = None
                await session.flush()
                old = await activity_detail(session, event.id, admin=False)
                step = next(step for step in old["activity"].steps if step.kind == "garage")
                assert step.tone == "information"
                assert step.text.endswith("No command was sent. The reason wasn’t recorded.")
                assert "evidence" not in old


async def test_failed_garage_discovery_cannot_undo_primary_admission(h, monkeypatch):
    person_id, _ = await resident()
    async with AsyncSessionLocal() as session:
        (await session.get(Person, person_id)).garage_door_entity_ids = ["synthetic-garage"]
        await session.commit()
    discovery = AsyncMock(side_effect=OSError("unavailable"))
    monkeypatch.setattr(hardware, "get_access_device_service", lambda: SimpleNamespace(list_devices=discovery))
    await process(h.service(), read())
    discovery.assert_awaited_once()
    saga, = await rows(MovementSagaRecord)
    assert saga.admission_status == "verified"
    assert (await rows(Presence))[0].state == PresenceState.PRESENT
    assert len(await rows(GateCommandRecord)) == 1
    audit, = [a for a in await rows(AuditLog) if a.action == "garage_door.automatic.interrupted"]
    assert audit.outcome == "not_sent" and audit.metadata_["access_event_id"] == str(saga.access_event_id)


async def test_reconciliation_completed_before_finalizer_resumes_is_not_overwritten(h, monkeypatch):
    from app.services.access import execution
    await resident(); h.result_state = GateState.CLOSED
    original = execution.open_gate_for_access_event
    async def open_and_reconcile(*args, **kwargs):
        outcome = await original(*args, **kwargs)
        assert outcome.requires_reconciliation
        await h.record_open_observation()
        assert await reconciliation.MovementReconciliationService().reconcile_once() == 1
        return outcome
    monkeypatch.setattr(execution, 'open_gate_for_access_event', open_and_reconcile)
    await process(h.service(), read())
    saga, = await rows(MovementSagaRecord); event, = await rows(AccessEvent)
    assert saga.state == MovementSagaState.COMPLETED and saga.presence_committed
    assert not saga.reconciliation_required
    assert event.raw_payload['movement_saga']['state'] == 'completed'
    assert event.raw_payload['movement_saga']['presence_committed']
    assert len(await rows(HaPresenceDesired)) == 1 and len(h.gate_calls) == 1


async def test_optional_visitor_completion_preserves_committed_transition_snapshot(h):
    first = read('VISIT02')
    async with AsyncSessionLocal() as session:
        visitor = VisitorPass(visitor_name='Synthetic visitor snapshot', expected_time=first.captured_at,
            status=VisitorPassStatus.ACTIVE, window_minutes=30)
        session.add(visitor)
        await session.commit()
    await process(h.service(), first)
    event, = await rows(AccessEvent)
    pass_row, = await rows(VisitorPass)
    reservation, = await rows(VisitorPassReservationRecord)
    assert reservation.state == 'consumed' and pass_row.arrival_event_id == event.id
    await publish_current()
    payload = next(payload for name, payload in h.publications if name == 'visitor_pass.used')
    assert payload['visitor_pass']['status'] == 'used'
    assert payload['visitor_pass']['arrival_event_id'] == str(event.id)
    triggers = {row.trigger_event for row in await rows(NotificationRun)}
    assert {'visitor_pass_used', 'visitor_pass_vehicle_arrived'} <= triggers


async def test_blocked_vehicle_provider_does_not_delay_next_lpr_decision(h, monkeypatch):
    from app.services import vehicle_information_jobs as jobs
    await resident()
    entered = asyncio.Event()
    release = asyncio.Event()
    async def blocked(*args, **kwargs):
        entered.set()
        await release.wait()
    monkeypatch.setattr(jobs, "get_vehicle_information_service", lambda: SimpleNamespace(lookup=blocked))
    arrival = read()
    await process(h.service(), arrival)
    worker = jobs.VehicleInformationWorker()
    claimed = await worker._claim()
    assert len(claimed) == 1
    task = asyncio.create_task(worker._process(*claimed[0]))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        # A distinct movement must pass the existing gate-cycle suppression rules.
        departure = read(gate="closing", at=arrival.captured_at+timedelta(minutes=5))
        await asyncio.wait_for(process(h.service(), departure), timeout=5)
        events = await rows(AccessEvent)
        assert len(events) == 2 and any(event.direction == AccessDirection.EXIT for event in events)
        assert len(h.gate_calls) == 1 and not task.done()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("plate,registrations,passes,expected", [
    ("AB10CDE", ["AB10CDZ"], [], "resident"),
    ("AB10CDE", ["AB10CDZ", "AB10CDF"], [None], "denied"),
    ("AB10CDE", ["AB10CDE", "AB-10CDE"], [None], "denied"),
    ("AB10CDE", ["AB10CDE"], [None], "inactive"),
    ("AB10CDE", [], ["OTHER"], "denied"),
    ("AB10CDE", [], [None, None], "denied"),
    ("AB10CDE", [], ["AB10CDE", "AB10CDE", None], "denied"),
    ("AB10CDE", ["AB10CDZ"], [None, "AB10CDE"], "visitor"),
    ("AB10CDE", [], [None, "AB10CDE"], "visitor"),
])
async def test_registration_authority_is_unambiguous(h, plate, registrations, passes, expected):
    observation = read(plate)
    async with AsyncSessionLocal() as session:
        session.add_all(Vehicle(registration_number=registration, is_active=expected != "inactive")
                        for registration in registrations)
        session.add_all(VisitorPass(visitor_name="Visitor", number_plate=value, expected_time=observation.captured_at,
                        window_minutes=30, status=VisitorPassStatus.ACTIVE) for value in passes)
        await session.commit()
    await process(h.service(), observation)
    event, = await rows(AccessEvent)
    if expected in ("denied", "inactive"):
        assert event.decision == AccessDecision.DENIED and not h.gate_calls
        assert not await rows(GateCommandRecord)
        assert all(row.status == VisitorPassStatus.ACTIVE for row in await rows(VisitorPass))
    else:
        assert event.decision == AccessDecision.GRANTED and len(h.gate_calls) == 1
        if expected == "resident":
            assert event.vehicle_id and event.registration_number == "AB10CDZ"
            assert plate in str(event.raw_payload) and "corrected" in str(event.raw_payload)
            async with AsyncSessionLocal() as session:
                story = await activity_detail(session, event.id, admin=False)
                assert "corrected" in story["activity"].steps[0].text
        else:
            assert not event.vehicle_id
            used, = [row for row in await rows(VisitorPass) if row.arrival_event_id == event.id]
            assert used.number_plate == plate
            assert all(row.status == VisitorPassStatus.ACTIVE for row in await rows(VisitorPass) if row.id != used.id)


async def test_activity_projects_the_same_visit_for_both_roles_without_leaking_private_records(h):
    from fastapi import FastAPI
    import httpx
    from app.api.dependencies import current_user
    from app.api.v1 import events, access, missed_exit_recovery

    person_id, _ = await resident()
    await process(h.service(), read())
    event, = await rows(AccessEvent)
    saga, = await rows(MovementSagaRecord)
    async with AsyncSessionLocal() as session:
        # Later changes cannot rewrite earlier presence. Private fields must not be copied.
        (await session.get(Presence, person_id)).state = PresenceState.EXITED
        movement = await session.get(MovementSagaRecord, saga.id)
        movement.failure_detail = "PRIVATE_RECEIPT"
        movement.decision_payload = {"phone": "PRIVATE_PHONE"}
        run = await session.scalar(select(NotificationRun).where(NotificationRun.trigger_event == "authorized_entry"))
        run.context = {"secret": "PRIVATE_RECIPIENT"}
        run.status, run.delivered_count = "provider_accepted", 1
        await session.commit()
    app = FastAPI()
    app.include_router(events.router, prefix="/api/v1")
    app.include_router(access.router, prefix="/api/v1/access")
    app.include_router(missed_exit_recovery.router, prefix="/api/v1/missed-exit-recovery")
    user = SimpleNamespace(id=uuid.uuid4(), role="standard")
    app.dependency_overrides[current_user] = lambda: user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://synthetic") as client:
        path = f"/api/v1/events/{event.id}"
        response = await client.get(path)
        assert response.status_code == 200, response.text
        family = response.json()
        assert "evidence" not in family and "PRIVATE_" not in response.text and "notification" not in response.text
        assert "updated to inside" in response.text
        assert family["movement_saga"] is None and family["outcome"] == "confirmed"
        history = await client.get("/api/v1/events/history")
        assert history.status_code == 200 and history.json()["items"][0]["movement_saga"] is None
        assert all(key not in history.text for key in ("gate_commands", "PRIVATE_", "decision_payload", "intent_payload"))
        for resource in ("access/movements", "access/movements/history", f"access/movements/{saga.id}"):
            assert (await client.get(f"/api/v1/{resource}")).status_code == 403
        assert (await client.get("/api/v1/access/gate-commands")).status_code == 403
        assert (await client.get("/api/v1/missed-exit-recovery/attempts")).status_code == 403
        assert (await client.get(path + "/candidates")).status_code == 403
        user.role = "admin"
        result = await client.get(path)
        assert result.status_code == 200 and "PRIVATE_" not in result.text
        admin = result.json()
        assert admin["activity"]["steps"][:-1] == family["activity"]["steps"]
        assert "provider accepted" in admin["activity"]["steps"][-1]["text"]
        assert {r["kind"] for r in admin["evidence"]} >= {"audit", "movement", "gate", "notification"}
        assert any(r["id"] == str(run.id) for r in admin["evidence"])


async def test_accepted_gate_becomes_actionable_after_evidence_window_without_resend(h):
    await resident()
    h.result_state = GateState.CLOSED
    await process(h.service(), read())
    assert not await rows(Anomaly)
    async with AsyncSessionLocal() as session:
        command = await session.scalar(select(GateCommandRecord))
        command.completed_at -= timedelta(minutes=3)
        event = command.access_event_id
        await session.commit()
    service = reconciliation.MovementReconciliationService()
    await service.reconcile_once()
    await service.reconcile_once()
    issue, = await rows(Anomaly)
    assert issue.context["problem"] == "gate" and not issue.resolved_at
    async with AsyncSessionLocal() as session:
        detail = await activity_detail(session, event, admin=False)
        gate = next(step for step in detail["activity"].steps if step.kind == "gate")
        assert gate.tone == "failure" and "accepted" in gate.text
    await h.record_open_observation()
    await service.reconcile_once()
    assert (await rows(Anomaly))[0].resolved_at and len(h.gate_calls) == 1
