"""Automatic phone recovery through real PostgreSQL decision/claim transactions.

The guarded namespace permits only disposable PostgreSQL/Redis. No worker,
lifespan, camera, notification sender or actuator is started by these tests.
"""
from test_recovery_boundaries import Trace as BoundaryTrace
from test_recovery_boundaries import isolated_resources as isolated_resources

import asyncio
import json
import statistics
import time
import tracemalloc
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete, event as sql_event, func, select, text

from app.db.session import AsyncSessionLocal
from app.models import (AccessEvent, Anomaly, GateStateObservation, NotificationRun, LprIngestEvent, MissedExitRecoveryAttempt,
                        MovementSagaRecord, Person, Presence, ResidentRecoveryJourney,
                        SystemSetting, Vehicle)
from app.models.enums import AccessDecision, AccessDirection, PresenceState, TimingClassification
from app.modules.gate.base import CommandDelivery, GateState
from app.modules.lpr.base import PlateRead
from app.services import resident_recovery as recovery
from app.services import resident_location_refresh as location
from app.services import resident_phone_arrivals as arrivals
from app.services import notifications
from app.services.access import recovery_camera as motion_camera
from app.modules.unifi_protect.client import ProtectMedia
from app.services.access import authorization, evidence, execution, hardware, recovery_evidence_lane
from app.services.access.activity import activity_detail
from app.services.access.execution import AccessExecution
from app.services.access.reads import (GATE_OBSERVATION_PAYLOAD_KEY,
    KNOWN_VEHICLE_PLATE_MATCH_PAYLOAD_KEY, LPR_INGEST_EVENT_PAYLOAD_KEY)
from app.services.access_device_configuration import AccessDeviceConfiguration
from app.services.gate_commands import GateCommandOutcome
from app.services.lpr_ingest import LprIngestRepository
from access_window_fixture import claimed_window
from app.services.movement.sessions import MovementSessionService
from app.services.movement_ledger import get_movement_ledger_repository
from app.services.resident_recovery_evidence import configuration_binding
from app.services.notification_authorization import NotificationAuthorization
from app.services.settings import get_runtime_config_for_session as load_runtime
from test_resident_recovery import target_plan

pytestmark = pytest.mark.asyncio
SETTINGS = {"missed_exit_recovery_enabled": True,
    "missed_exit_recovery_gate_latitude": 51.0, "missed_exit_recovery_gate_longitude": -1.0,
    "gate_admission_device_key": "synthetic_entry"}


class Trace(BoundaryTrace):
    trace_id = "synthetic-automatic-recovery"

    def start_span(self, *args, **kwargs):
        return SimpleNamespace(span_id="synthetic-span", finish=lambda **kwargs: None)


class Harness:
    def __init__(self):
        self.transport = {"home_assistant_url": "https://synthetic.invalid",
                          "home_assistant_token": "synthetic-only", "apprise_urls": ""}
        self.intents = []
        self.authorized = []
        self.refusals = []
        self.pause_config = None
        self.ingest = LprIngestRepository()
        self.service = AccessExecution(get_movement_ledger_repository(),
            MovementSessionService())

    async def runtime(self, session):
        pause, self.pause_config = self.pause_config, None
        if pause:
            entered, release = pause
            entered.set()
            await release.wait()
        return replace(await load_runtime(session), site_timezone="UTC",
                       schedule_default_policy="allow", **self.transport)

    async def current_runtime(self):
        async with AsyncSessionLocal() as session:
            return await self.runtime(session)

    async def execute_open(self, intent):
        self.intents.append(intent)
        # Exercise the real final automatic authority seam after the decision,
        # intake success and one-shot journey claim have committed independently.
        async with AsyncSessionLocal() as session:
            event = await session.get(AccessEvent, uuid.UUID(intent.event_id))
            intake = await session.scalar(select(LprIngestEvent).where(
                LprIngestEvent.access_event_id == event.id))
            trip = await session.get(ResidentRecoveryJourney, event.person_id)
            assert event.decision == AccessDecision.GRANTED
            assert intake.status == "succeeded"
            durable_recovery = event.raw_payload["direction_resolution"].get("missed_exit_recovery")
            if trip is not None:
                assert trip.claimed_event_id == event.id and trip.consumed_at is not None
            if durable_recovery:
                assert trip is not None
                assert durable_recovery["target_plan"] == target_plan() == intent.target_plan
            try:
                await intent.authorize_dispatch(session)
            except ValueError as exc:
                self.refusals.append(str(exc))
            else:
                self.authorized.append(event.id)
            await session.rollback()
        now = datetime.now(UTC)
        return GateCommandOutcome(intent=intent, accepted=False, state=GateState.UNKNOWN,
            detail="Synthetic no-send; final authority checked", started_at=now, completed_at=now,
            command_id=None, delivery=CommandDelivery.NOT_SENT, reconciliation_required=False)

    async def execute(self, read, *, direction_read=None):
        async with AsyncSessionLocal() as session:
            identity = uuid.UUID(read.raw_payload[LPR_INGEST_EVENT_PAYLOAD_KEY]["id"])
            if (await session.get(LprIngestEvent, identity)).status == "succeeded":
                return None
        async with claimed_window(read) as (window, claim):
            return await self.service.execute(window, claim=claim, read=read, direction_read=direction_read or read,
                runtime=await self.current_runtime(), trace=Trace(),
                finalize_started_at=datetime.now(UTC), webhook_trace={})

    async def assert_dispatch(self, intent):
        async with AsyncSessionLocal() as session:
            await intent.authorize_dispatch(session)
            await session.rollback()


async def connect(runtime):
    # Vendor lifecycle binds the authenticated socket to the current transport.
    from app.modules.home_assistant.input_boolean_contracts import home_assistant_connection_fingerprint
    recovery.invalidate_connection(connected=True,
        connection_binding=home_assistant_connection_fingerprint(runtime))


@pytest_asyncio.fixture(autouse=True)
async def h(isolated_resources, monkeypatch):
    async with AsyncSessionLocal() as session:
        await session.execute(text("TRUNCATE gate_state_observations, lpr_coordinator_state, ha_presence_effect_resolutions, ha_presence_effects, ha_presence_targets, ha_presence_desired, ha_presence_coordinator, people, vehicles, access_events, movement_sagas, movement_sessions, lpr_ingest_events, notification_action_contexts, notification_runs CASCADE"))
        session.add_all([SystemSetting(key=key, category="missed_exit_recovery", value={"plain": value},
            is_secret=False) for key, value in SETTINGS.items()])
        await session.commit()
    value = Harness()
    for module in (recovery, execution, recovery_evidence_lane, authorization, location):
        monkeypatch.setattr(module, "get_runtime_config_for_session", value.runtime)
    monkeypatch.setattr(evidence, "get_runtime_config", value.current_runtime)
    monkeypatch.setattr(AccessDeviceConfiguration, "preview_gate_open", AsyncMock(return_value=target_plan()))
    monkeypatch.setattr(evidence, "recovery_camera",
        AsyncMock(return_value={"direction": "unknown", "confidence": 0.0,
                               "reason": "Synthetic inert camera"}))
    monkeypatch.setattr(hardware, "get_gate_command_coordinator",
        lambda: SimpleNamespace(execute_open=value.execute_open))
    await connect(await value.current_runtime())
    try:
        yield value
    finally:
        recovery.invalidate_connection()
        async with AsyncSessionLocal() as session:
            await session.execute(delete(SystemSetting).where(SystemSetting.key.in_(SETTINGS)))
            await session.commit()


async def seed(h, *, trip=True, arrival_age=5):
    async with AsyncSessionLocal() as session:
        now = await session.scalar(select(func.clock_timestamp()))
        person = Person(display_name="Synthetic automatic owner", is_active=True,
            missed_exit_recovery_enabled=True, missed_exit_recovery_tracker_entity_id="device_tracker.synthetic",
            home_assistant_mobile_app_notify_service="notify.mobile_app_synthetic_automatic")
        session.add(person)
        await session.flush()
        vehicles = [Vehicle(registration_number=plate, person_id=person.id, is_active=True)
                    for plate in ("SYNPA1", "SYNPA2")]
        session.add_all(vehicles)
        await session.flush()
        entries = [AccessEvent(vehicle_id=vehicle.id, person_id=person.id,
            registration_number=vehicle.registration_number, direction=AccessDirection.ENTRY,
            decision=AccessDecision.GRANTED, confidence=1, source="synthetic_prior_lpr",
            occurred_at=now-timedelta(hours=1), timing_classification=TimingClassification.UNKNOWN,
            raw_payload={}) for vehicle in vehicles]
        session.add_all(entries)
        await session.flush()
        session.add(Presence(person_id=person.id, state=PresenceState.PRESENT,
            last_changed_at=entries[0].occurred_at, last_event_id=entries[0].id))
        if trip:
            arrival = now - timedelta(seconds=arrival_age)
            samples = [{"at": (arrival-timedelta(seconds=age)).isoformat(), "distance_m": distance,
                "accuracy_m": 20} for age,distance in [(415,1500), (115,700), (55,350), (0,100)]]
            session.add(ResidentRecoveryJourney(person_id=person.id, epoch=recovery._epoch,
                binding=configuration_binding(person, await h.runtime(session)), samples=samples,
                latest_at=arrival))
        await session.commit()
        return SimpleNamespace(person=person, vehicles=vehicles, now=now)


async def plate_read(h, item, index=0, *, gate="closed", explicit=None, capture_age=0,
                     source="synthetic_automatic_lpr", detected_plate=None):
    async with AsyncSessionLocal() as session:
        observed = await session.scalar(select(func.clock_timestamp()))
    captured = observed-timedelta(seconds=capture_age)
    vehicle = item.vehicles[index]
    raw = {"cameraId": "synthetic-camera", "eventId": str(uuid.uuid4()),
        GATE_OBSERVATION_PAYLOAD_KEY: {"state": gate, "observed_at": observed.isoformat()},
        KNOWN_VEHICLE_PLATE_MATCH_PAYLOAD_KEY: {"exact": True,
            "registration_number": vehicle.registration_number,
            "observed_registration_number": vehicle.registration_number}}
    if explicit:
        raw["direction"] = explicit
    read = PlateRead(detected_plate or vehicle.registration_number, 1.0, source, captured, raw)
    intake, created = await h.ingest.persist_read(read, received_at=captured,
        idempotency_key=f"synthetic-auto:{raw['eventId']}", normalized_payload={
            "registration_number": read.registration_number, "captured_at": captured.isoformat(),
            "source": read.source, "confidence": read.confidence, "raw_payload": raw})
    assert created
    return replace(read, raw_payload={**raw, LPR_INGEST_EVENT_PAYLOAD_KEY: {"id": str(intake.id)}})


async def rows(model):
    async with AsyncSessionLocal() as session:
        return list((await session.scalars(select(model))).all())


async def trip_for(item):
    async with AsyncSessionLocal() as session:
        return await session.get(ResidentRecoveryJourney, item.person.id)


@pytest.mark.parametrize("arrival_age,capture_age,direction_offset", [(290, 0, 0), (0, 2, 0), (0, 75, 0), (301, 0, 2)])
async def test_phone_timing_reaches_final_gate_authorization(h, arrival_age, capture_age, direction_offset):
    item = await seed(h, arrival_age=arrival_age)
    read = await plate_read(h, item, capture_age=capture_age)
    direction = replace(read, captured_at=read.captured_at - timedelta(seconds=direction_offset))
    event_id = await h.execute(read, direction_read=direction)
    assert h.authorized == [event_id], h.refusals
    assert len(h.intents) == 1
    attempt, = await rows(MissedExitRecoveryAttempt)
    assert attempt.method == "phone_automatic" and attempt.action_context_id is None
    async with AsyncSessionLocal() as session:
        family = await activity_detail(session, event_id, admin=False)
        admin = await activity_detail(session, event_id, admin=True)
        assert "phone" not in str(family).lower() and "evidence" not in family
        assert any(step.text == "The return was confirmed." for step in family["activity"].steps)
        assert any("Phone location" in step.text for step in admin["activity"].steps)
    assert not [run for run in await rows(NotificationRun) if run.trigger_event == location.TRIGGER]
    if capture_age > 60:
        async with AsyncSessionLocal() as session:
            with pytest.raises(authorization.RecognitionAuthorizationDenied, match="60 seconds"):
                await authorization.assert_current_recognition_authorization(session, event_id=event_id)


async def gps_state(latitude):
    async with AsyncSessionLocal() as session:
        now = await session.scalar(select(func.clock_timestamp()))
    return {"state": "not_home", "last_updated": now.isoformat(), "attributes": {
        "source_type": "gps", "latitude": latitude, "longitude": -1.0, "gps_accuracy": 20}}


async def stale_trip(h):
    item = await seed(h)
    async with AsyncSessionLocal() as session:
        row = await session.get(ResidentRecoveryJourney, item.person.id)
        row.samples = [{"at": (item.now-timedelta(seconds=age)).isoformat(), "distance_m": distance,
                        "accuracy_m": 3} for age, distance in [(740, 6762), (440, 3550), (140, 1197)]]
        row.latest_at = item.now-timedelta(seconds=140)
        await session.commit()
    return item


async def fresh_fix(item):
    old = await gps_state(51.01077)
    old["last_updated"] = (item.now-timedelta(seconds=140)).isoformat()
    await recovery.observe_tracker(item.person.missed_exit_recovery_tracker_entity_id,
                                   await gps_state(51.00006), old)


async def pending_phone_arrival(h, *, read_age=75):
    item = await seed(h)
    async with AsyncSessionLocal() as session:
        journey = await session.get(ResidentRecoveryJourney, item.person.id)
        journey.samples = [{"at": (item.now - timedelta(seconds=age)).isoformat(), "distance_m": metres,
            "accuracy_m": 3} for age, metres in [(600, 1800), (186, 700), (120, 330)]]
        journey.latest_at = item.now - timedelta(seconds=120)
        await session.commit()
    read = await plate_read(h, item, capture_age=read_age)
    await h.execute(read)
    attempt, = await rows(MissedExitRecoveryAttempt)
    assert attempt.outcome == "awaiting_resident" and not h.intents
    return item, attempt.action_context_id


async def open_and_close(gate_key):
    async with AsyncSessionLocal() as session:
        now = await session.scalar(select(func.clock_timestamp()))
        for seconds, state, previous in [(2, "open", "closed"), (1, "closed", "open")]:
            session.add(GateStateObservation(gate_entity_id=gate_key, observed_at=now-timedelta(seconds=seconds),
                state=state, previous_state=previous, source="synthetic"))
        await session.commit()


@pytest.mark.parametrize("gate_cycle", [None, "synthetic_entry", "unrelated_gate"])
async def test_late_phone_fix_consumes_original_encounter_only_if_gate_stayed_closed(h, monkeypatch, gate_cycle):
    from test_resident_recovery import inert_command, invoke_action
    from app.services import event_bus as events, gate_commands

    item, context_id = await pending_phone_arrival(h)
    bus = events.EventBus(redis_url="")
    monkeypatch.setattr(events, "event_bus", bus)
    monkeypatch.setattr(arrivals, "event_bus", bus)
    if gate_cycle:
        await open_and_close(gate_cycle)
    send = AsyncMock(side_effect=inert_command)
    monkeypatch.setattr(arrivals, "get_gate_controller", lambda _: SimpleNamespace(
        current_state=AsyncMock(return_value=GateState.CLOSED)))
    coordinator = lambda: SimpleNamespace(execute_open=send)
    monkeypatch.setattr(arrivals, "get_gate_command_coordinator", coordinator)
    monkeypatch.setattr(gate_commands, "get_gate_command_coordinator", coordinator)

    finished = asyncio.Event()
    complete = arrivals.complete_phone_arrival
    async def complete_and_signal(identity):
        await complete(identity)
        finished.set()
    monkeypatch.setattr(arrivals, "complete_phone_arrival", complete_and_signal)
    worker = arrivals.ResidentPhoneArrivals()
    worker.start()
    try:
        await fresh_fix(item)
        await asyncio.wait_for(finished.wait(), timeout=5)
    finally:
        await worker.stop()
    attempt, = await rows(MissedExitRecoveryAttempt)
    if gate_cycle == "synthetic_entry":
        assert attempt.reason == "gate_opened_since_read" and attempt.recovery_event_id is None
    else:
        assert attempt.method == "phone_automatic" and attempt.recovery_event_id
        assert send.await_count == 1
        assert send.await_args.args[0].metadata["authority"] == "phone_automatic"
        assert attempt.checks["latest_age_at_capture_s"] < -60
        async with AsyncSessionLocal() as session:
            original = await activity_detail(session, attempt.event_id, admin=True)
            later = await activity_detail(session, attempt.recovery_event_id, admin=True)
        assert original["activity"].related_event_id == attempt.recovery_event_id
        assert "Access denied" in original["activity"].title
        assert later["activity"].related_event_id == attempt.event_id
        assert any("Phone location" in step.text for step in later["activity"].steps)
        assert not any("Phone location" in step.text for step in original["activity"].steps)
    await invoke_action(recovery.PREFIX + recovery.token_for(context_id))
    await complete(context_id)
    assert send.await_count == (0 if gate_cycle == "synthetic_entry" else 1)


async def test_resident_tap_racing_late_phone_fix_issues_one_command(h, monkeypatch):
    from test_resident_recovery import inert_command, invoke_action
    from app.services import gate_commands

    item, context_id = await pending_phone_arrival(h)
    await fresh_fix(item)
    send = AsyncMock(side_effect=inert_command)
    monkeypatch.setattr(gate_commands, "get_gate_command_coordinator", lambda: SimpleNamespace(execute_open=send))
    monkeypatch.setattr(arrivals, "get_gate_command_coordinator", gate_commands.get_gate_command_coordinator)
    monkeypatch.setattr(arrivals, "get_gate_controller", lambda _: SimpleNamespace(
        current_state=AsyncMock(return_value=GateState.CLOSED)))
    await asyncio.gather(arrivals.complete_phone_arrival(context_id),
                         invoke_action(recovery.PREFIX + recovery.token_for(context_id)))
    send.assert_awaited_once()
    attempt, = await rows(MissedExitRecoveryAttempt)
    assert attempt.recovery_event_id and attempt.method in {"phone_automatic", "resident_confirmation"}


async def test_gate_cycle_between_phone_decision_and_dispatch_refuses_command(h):
    item = await seed(h)
    event_id = await h.execute(await plate_read(h, item, capture_age=10))
    assert h.authorized == [event_id]
    await open_and_close("synthetic_entry")
    with pytest.raises(ValueError, match="gate_opened_since_read"):
        await h.assert_dispatch(h.intents[0])


async def test_new_read_after_gate_cycle_gets_its_own_approval(h, monkeypatch):
    item, first_context = await pending_phone_arrival(h)
    await open_and_close("synthetic_entry")
    async def no_new_fix(refresh):
        return replace(refresh, expires_at=datetime.now(UTC))
    monkeypatch.setattr(recovery_evidence_lane, "wait_for_location", no_new_fix)
    fresh_event = await h.execute(await plate_read(h, item))
    attempts = await rows(MissedExitRecoveryAttempt)
    previous = next(row for row in attempts if row.action_context_id == first_context)
    current = next(row for row in attempts if row.event_id == fresh_event)
    assert previous.outcome == "revoked" and previous.reason == "gate_opened_since_read"
    assert current.outcome == "awaiting_resident"
    assert current.action_context_id is not None and current.action_context_id != first_context


async def test_gate_history_cost_with_an_uninterrupted_arrival(h, tmp_path):
    # Compare the previous safety checks with those same checks plus gate continuity.
    report = []
    async with AsyncSessionLocal() as session:
        connection = await session.connection()
        captured = await session.scalar(select(func.clock_timestamp()))
        for population in (250, 25000):
            await session.execute(text("DELETE FROM gate_state_observations"))
            await session.execute(text("""
                INSERT INTO gate_state_observations
                    (id, gate_entity_id, state, observed_at, source, created_at, updated_at)
                SELECT gen_random_uuid(), 'synthetic_entry', CASE WHEN n % 2 = 0 THEN 'open' ELSE 'closed' END,
                       CAST(:captured AS timestamptz) - n * interval '1 second', 'synthetic', now(), now()
                FROM generate_series(1, :population) n
            """), {"captured": captured, "population": population})
            await session.execute(text("ANALYZE gate_state_observations"))
            metrics = {}
            for extended in (False, True):
                elapsed = []
                tracemalloc.start()
                try:
                    for _ in range(5):
                        started = time.perf_counter()
                        reason = await recovery.blockers(session)
                        if extended and await recovery.gate_moved_since(session, "synthetic_entry", captured):
                            reason = "gate_opened_since_read"
                        elapsed.append((time.perf_counter() - started) * 1000)
                        assert reason is None
                    metrics["with_history" if extended else "before"] = {
                        "median_ms": statistics.median(elapsed), "peak_python_bytes": tracemalloc.get_traced_memory()[1],
                        "result_json_bytes": len(json.dumps(reason).encode())}
                finally:
                    tracemalloc.stop()
            queries = []
            def capture(_conn, _cursor, statement, parameters, _context, _many):
                queries.append((statement, parameters))
            sql_event.listen(connection.sync_connection, "before_cursor_execute", capture)
            try:
                assert not await recovery.gate_moved_since(session, "synthetic_entry", captured)
            finally:
                sql_event.remove(connection.sync_connection, "before_cursor_execute", capture)
            (statement, parameters), = queries
            plan = (await connection.exec_driver_sql("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + statement,
                                                      parameters)).scalar_one()
            if isinstance(plan, str):
                plan = json.loads(plan)
            assert plan[0]["Plan"]["Actual Rows"] == 0
            if population == 25000:
                assert "Index" in json.dumps(plan)
            report.append({"historical_gate_observations": population, "additional_queries": len(queries),
                           "metrics": metrics, "plan": plan})
    (tmp_path / "resident-gate-history-cost.json").write_text(json.dumps(report, indent=2))


async def test_open_gate_sample_discards_pending_encounter_even_before_history_arrives(h, monkeypatch):
    from test_resident_recovery import invoke_action
    from app.services import gate_commands

    item, context_id = await pending_phone_arrival(h)
    await fresh_fix(item)
    state = AsyncMock(side_effect=[GateState.OPENING, GateState.CLOSED])
    monkeypatch.setattr(arrivals, "get_gate_controller", lambda _: SimpleNamespace(current_state=state))
    send = AsyncMock()
    monkeypatch.setattr(arrivals, "get_gate_command_coordinator", lambda: SimpleNamespace(execute_open=send))
    monkeypatch.setattr(gate_commands, "get_gate_command_coordinator", arrivals.get_gate_command_coordinator)
    await arrivals.complete_phone_arrival(context_id)
    await arrivals.complete_phone_arrival(context_id)
    await invoke_action(recovery.PREFIX + recovery.token_for(context_id))
    attempt, = await rows(MissedExitRecoveryAttempt)
    assert attempt.reason == "gate_opened_since_read" and attempt.outcome == "revoked"
    send.assert_not_awaited()


async def test_requested_fix_completes_admission_and_request_is_single_use(h, monkeypatch):
    item = await stale_trip(h)
    original_wait = location.wait_for_location
    request_ids = []

    async def respond(refresh):
        request_ids.append(refresh.run_id)
        async with AsyncSessionLocal() as session:
            run = await session.get(NotificationRun, refresh.run_id)
            assert run.delivery_plan[0]["action"]["message"] == "request_location_update"
            assert await location.authorize_output(session, run.context, run.id, run.delivery_plan[0]["action"]) is None
            authority = NotificationAuthorization(config=h.runtime, actionable=lambda: None)
            for final in (False, True):
                _config, policy = await authority.authorize_attempt_with_config(session, run.context,
                    run.id, action=run.delivery_plan[0]["action"], final=final)
                assert policy is None
        service = notifications.NotificationService()
        service.authorization = authority
        monkeypatch.setattr(service, "delivery_config", h.current_runtime)
        send = AsyncMock()
        monkeypatch.setattr(notifications.HomeAssistantMobileAppNotifier, "send", send)
        assert await service.dispatcher.run_once(refresh.run_id)
        send.assert_awaited_once()
        assert send.await_args.args[2] == "request_location_update"
        async with AsyncSessionLocal() as session:
            sent = await session.get(NotificationRun, refresh.run_id)
            assert sent.delivered_count == 1 and sent.status == "provider_accepted"
        await fresh_fix(item)
        return await original_wait(refresh)

    monkeypatch.setattr(recovery_evidence_lane, "wait_for_location", respond)
    monkeypatch.setattr(location, "get_gate_controller", lambda _: SimpleNamespace(
        current_state=AsyncMock(return_value=GateState.CLOSED)))
    read = await plate_read(h, item)
    event_id = await h.execute(read)
    assert len(request_ids) == len(h.intents) == len(h.authorized) == 1
    async with AsyncSessionLocal() as session:
        event = await session.get(AccessEvent, event_id)
        assert event.direction == AccessDirection.ENTRY and event.decision == AccessDecision.GRANTED
        assert (await session.get(Presence, item.person.id)).state == PresenceState.PRESENT
        attempt = (await session.scalars(select(MissedExitRecoveryAttempt).where(
            MissedExitRecoveryAttempt.event_id == event_id))).one()
        assert attempt.method == "phone_automatic" and attempt.action_context_id is None
        assert event.raw_payload["direction_resolution"]["missed_exit_recovery"]["checks"]["requested_fix"]
        run = await session.get(NotificationRun, request_ids[0])
        assert await location.authorize_output(session, run.context, run.id, run.delivery_plan[0]["action"]) == "location_request_encounter_ended"
    await h.execute(read)
    assert len(h.intents) == 1


@pytest.mark.parametrize("movement", ["stationary", "exit"])
async def test_held_refresh_falls_back_to_same_plate_motion_or_approval(h, monkeypatch, movement):
    item = await stale_trip(h)
    plate = item.vehicles[0].registration_number

    async def rejected(refresh):
        # Reproduce a prepared-plan rejection only in this synthetic database.
        async with AsyncSessionLocal.begin() as session:
            run = await session.get(NotificationRun, refresh.run_id)
            step = run.delivery_plan[0]
            run.delivery_plan = [{**step, "action": {**step["action"], "unexpected": True}}]
        async with asyncio.TaskGroup() as tasks:
            waiter = tasks.create_task(location.wait_for_location(refresh))
            # Exercise a hold committed while the phone waiter is already active.
            await asyncio.sleep(.05)
            assert await location.NotificationRunStore().claim(refresh.run_id) is None
            return await asyncio.wait_for(waiter, timeout=2)

    monkeypatch.setattr(recovery_evidence_lane, "wait_for_location", rejected)
    monkeypatch.setattr(evidence, "recovery_camera", motion_camera.recovery_camera)
    frames = AsyncMock(return_value=(ProtectMedia(b"synthetic-first", "image/jpeg"),
                                     ProtectMedia(b"synthetic-last", "image/jpeg")))
    monkeypatch.setattr(motion_camera, "get_unifi_protect_service", lambda: SimpleNamespace(direction_frames=frames))
    monkeypatch.setattr(motion_camera.telemetry, "store_artifact", AsyncMock(return_value={}))
    first = {"plate": plate, "box": [.1, .1, .8, .8]}
    last = first if movement == "stationary" else {"plate": plate, "box": [.3, .3, .65, .65]}
    monkeypatch.setattr(motion_camera, "get_fresh_runtime_config", AsyncMock(return_value=SimpleNamespace(
        automatic_openai_analysis_enabled=True, openai_api_key="synthetic")))
    monkeypatch.setattr(motion_camera, "analyze_automatic_frames", AsyncMock(
        return_value=json.dumps({"motion": "exit", "confidence": .99,
                                 "first": first, "last": last})))
    event_id = await h.execute(await plate_read(h, item))
    async with AsyncSessionLocal() as session:
        event = await session.get(AccessEvent, event_id)
        presence = await session.get(Presence, item.person.id)
        attempt = (await session.scalars(select(MissedExitRecoveryAttempt).where(
            MissedExitRecoveryAttempt.event_id == event_id))).one()
        assert attempt.checks["location_request_failure"] == "unsupported_action_configuration"
        if movement == "stationary":
            assert event.direction == AccessDirection.ENTRY and event.decision == AccessDecision.DENIED
            assert attempt.outcome == "awaiting_resident" and attempt.action_context_id
            assert presence.state == PresenceState.PRESENT and presence.last_event_id != event_id
        else:
            assert event.direction == AccessDirection.EXIT and event.decision == AccessDecision.GRANTED
            assert attempt.outcome == "departure" and attempt.action_context_id is None
            assert presence.state == PresenceState.EXITED and presence.last_event_id == event_id
    assert h.intents == []


async def test_location_timeout_uses_approval_without_outside_schedule_anomaly(h, monkeypatch):
    item = await stale_trip(h)

    async def timeout(refresh):
        return await location.wait_for_location(replace(refresh, expires_at=datetime.now(UTC)))

    monkeypatch.setattr(recovery_evidence_lane, "wait_for_location", timeout)
    await h.execute(await plate_read(h, item))
    assert h.intents == []
    assert await rows(Anomaly) == []
    attempts = await rows(MissedExitRecoveryAttempt)
    assert len(attempts) == 1 and attempts[0].outcome == "awaiting_resident"
    async with AsyncSessionLocal() as session:
        story = await activity_detail(session, attempts[0].event_id, admin=False)
        assert any("may have been missed" in step.text for step in story["activity"].steps)
        assert any(step.tone == "pending" and step.kind == "recovery" for step in story["activity"].steps)
    runs = await rows(NotificationRun)
    assert len([run for run in runs if run.trigger_event == location.TRIGGER]) == 1
    assert not any(run.trigger_event == "outside_schedule" for run in runs)
    # A second car/read cannot repeatedly wake the same resident's phone.
    await h.execute(await plate_read(h, item))
    assert len([run for run in await rows(NotificationRun) if run.trigger_event == location.TRIGGER]) == 1
    assert h.intents == []


async def test_cancelling_location_wait_closes_request_and_removes_wake_listener(h, monkeypatch):
    item = await stale_trip(h)
    entered = asyncio.Event()
    original_wait = location.wait_for_location
    listener_count = location.event_bus.status()["listeners"]

    async def waiting(refresh):
        entered.set()
        return await original_wait(refresh)

    monkeypatch.setattr(recovery_evidence_lane, "wait_for_location", waiting)
    task = asyncio.create_task(h.execute(await plate_read(h, item)))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    runs = [run for run in await rows(NotificationRun) if run.trigger_event == location.TRIGGER]
    assert len(runs) == 1 and runs[0].context[location.ORIGIN]["closed"]
    assert location.event_bus.status()["listeners"] == listener_count
    assert h.intents == []


async def test_request_never_extends_original_recognition_deadline(h, monkeypatch):
    item = await stale_trip(h)
    read = await plate_read(h, item, capture_age=58)
    wait = AsyncMock()
    monkeypatch.setattr(recovery_evidence_lane, "wait_for_location", wait)
    await h.execute(read)
    wait.assert_not_awaited()
    assert not [run for run in await rows(NotificationRun) if run.trigger_event == location.TRIGGER]
    assert h.intents == []


async def test_permission_revoked_during_refresh_cannot_open(h, monkeypatch):
    item = await stale_trip(h)

    async def revoke(refresh):
        async with AsyncSessionLocal() as session:
            person = await session.get(Person, item.person.id)
            person.is_active = False
            await session.commit()
        async with AsyncSessionLocal() as session:
            run = await session.get(NotificationRun, refresh.run_id)
            authority = NotificationAuthorization(config=h.runtime, actionable=lambda: None)
            _config, policy = await authority.authorize_attempt_with_config(session, run.context,
                run.id, action=run.delivery_plan[0]["action"], final=True)
            assert policy.action_skip == "location_request_revoked"
        await fresh_fix(item)
        return await location.wait_for_location(replace(refresh, expires_at=datetime.now(UTC)))

    monkeypatch.setattr(recovery_evidence_lane, "wait_for_location", revoke)
    await h.execute(await plate_read(h, item))
    assert h.intents == []


async def test_tracker_person_read_lock_allows_authorization_read_but_blocks_mutation(h):
    item = await seed(h)
    async with AsyncSessionLocal() as tracker, AsyncSessionLocal() as authority:
        await recovery.lock_owner(tracker, item.person.id, read_only=True)
        assert await recovery.lock_owner(authority, item.person.id, read_only=True, nowait=True)
        await authority.rollback()
        from sqlalchemy.exc import DBAPIError
        with pytest.raises(DBAPIError):
            await recovery.lock_owner(authority, item.person.id, nowait=True)
        await authority.rollback()


async def test_warm_ready_phone_local_evaluation_records_timings(h, capsys):
    item = await seed(h)
    read = await plate_read(h, item)
    measurements = []
    async with AsyncSessionLocal() as session:
        config = await h.runtime(session)
        for index in range(23):
            ready, reason, checks = await recovery.evaluate_phone(session,
                person=item.person, vehicle=item.vehicles[0], read=read, config=config, safety_block=await recovery.blockers(session))
            assert ready and reason == "phone_return_corroborated"
            if index >= 3:
                measurements.append(checks["phone_evaluation_ms"])
        await session.rollback()
    # Evidence, not a flaky wall-clock assertion or physical gate latency claim.
    with capsys.disabled():
        print("WARM_PHONE_EVALUATION " + json.dumps({"samples_ms": measurements,
            "median_ms": statistics.median(measurements), "max_ms": max(measurements)}))


async def test_concurrent_exact_reads_for_two_owned_cars_claim_at_most_one_return_and_replay_is_inert(h, monkeypatch):
    item = await seed(h)
    observations = [await plate_read(h, item, index) for index in (0, 1)]
    # The new production coordinator serializes finalization. Concurrent ready
    # inputs must still consume at most one original trip and never replay it.
    results = await asyncio.wait_for(asyncio.gather(*(h.execute(read) for read in observations)), 8)
    assert all(result is not None for result in results)
    attempts = await rows(MissedExitRecoveryAttempt)
    grants = [attempt for attempt in attempts if attempt.method == "phone_automatic"]
    assert len(attempts) == 2 and len(grants) == 1
    trip = await trip_for(item)
    assert trip.claimed_event_id == grants[0].event_id
    assert trip.consumed_at is not None and trip.samples == []
    live_sagas = [row for row in await rows(MovementSagaRecord) if row.source == "synthetic_automatic_lpr"]
    assert len(live_sagas) == 2 and sum(row.gate_command_required for row in live_sagas) == 1
    assert len(h.intents) == 1 and len(h.authorized) <= 1
    winner = next(read for read in observations if read.registration_number == grants[0].registration_number)
    assert await h.execute(winner) is None
    assert len(await rows(MissedExitRecoveryAttempt)) == 2
    assert len(h.intents) == 1
    assert all(row.status == "succeeded" and row.access_event_id for row in await rows(LprIngestEvent))


async def test_normal_committed_owner_entry_consumes_old_trip_across_all_vehicles(h):
    item = await seed(h)
    async with AsyncSessionLocal() as session:
        person = await session.get(Person, item.person.id)
        person.missed_exit_recovery_enabled = False
        # The ordinary open-gate arrival path requires an absent owner. A
        # PRESENT owner at an open gate is intentionally classified as EXIT,
        # before considering the camera's explicit direction hint.
        presence = await session.get(Presence, item.person.id)
        presence.state = PresenceState.EXITED
        await session.commit()
    observation = await plate_read(h, item, gate="open", explicit="entry")
    result = await h.execute(observation)
    async with AsyncSessionLocal() as session:
        event = await session.get(AccessEvent, result)
    assert event.decision == AccessDecision.GRANTED and event.direction == AccessDirection.ENTRY
    assert "missed_exit_recovery" not in event.raw_payload["direction_resolution"]
    trip = await trip_for(item)
    assert trip.samples == [] and trip.consumed_at is not None
    assert trip.claimed_event_id == result
    assert len(h.intents) == 1 and h.authorized == [result], h.refusals
    assert h.intents[0].target_plan is None  # Ordinary coordinator authority.


@pytest.mark.parametrize("mutation", ["near_gate", "new_away", "config", "reconnect"])
async def test_final_automatic_dispatch_uses_current_one_shot_trip_authority(h, mutation):
    item = await seed(h)
    result = await h.execute(await plate_read(h, item))
    async with AsyncSessionLocal() as session:
        event = await session.get(AccessEvent, result)
    assert event.raw_payload["direction_resolution"]["missed_exit_recovery"]["method"] == "phone_automatic"
    assert h.authorized == [result], h.refusals
    intent = h.intents[0]
    claimed = await trip_for(item)
    if mutation in {"near_gate", "new_away"}:
        new = await gps_state(51.0008 if mutation == "near_gate" else 51.01)
        old = await gps_state(51.001)
        await recovery.observe_tracker(item.person.missed_exit_recovery_tracker_entity_id, new, old)
    elif mutation == "config":
        async with AsyncSessionLocal() as session:
            setting = await session.get(SystemSetting, "missed_exit_recovery_gate_latitude")
            setting.value = {"plain": 51.01}
            await session.commit()
    else:
        await connect(await h.current_runtime())
    if mutation == "near_gate":
        current = await trip_for(item)
        assert current.claimed_event_id == claimed.claimed_event_id
        assert current.latest_at == claimed.latest_at and current.consumed_at == claimed.consumed_at
        await h.assert_dispatch(intent)
    else:
        with pytest.raises(ValueError):
            await h.assert_dispatch(intent)
    assert len(h.intents) == 1  # Dispatch checks never replay the inert command.


async def test_inflight_tracker_update_cannot_seed_an_epoch_created_while_waiting(h):
    item = await seed(h, trip=False)
    new, old = await gps_state(51.01), await gps_state(51.012)
    entered, release = asyncio.Event(), asyncio.Event()
    h.pause_config = entered, release
    task = asyncio.create_task(recovery.observe_tracker(item.person.missed_exit_recovery_tracker_entity_id, new, old))
    try:
        await asyncio.wait_for(entered.wait(), 8)
        # Reconnect invalidates the already-received callback's epoch.
        await connect(await h.current_runtime())
        release.set()
        await asyncio.wait_for(task, 8)
        assert await trip_for(item) is None
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_old_authenticated_socket_cannot_rebind_evidence_after_transport_configuration_changes(h):
    item = await seed(h)
    original = await trip_for(item)
    h.transport["home_assistant_token"] = "synthetic-replacement-value"
    new, old = await gps_state(51.0008), await gps_state(51.001)
    await recovery.observe_tracker(item.person.missed_exit_recovery_tracker_entity_id, new, old)
    current = await trip_for(item)
    assert current.epoch == original.epoch and current.binding == original.binding
    assert current.samples == original.samples and current.latest_at == original.latest_at


async def test_audited_historical_exit_allows_one_ordinary_arrival(h):
    from app.models import AuditLog
    from app.services.access.historical import HistoricalSessionInput, persist_historical_event_in_session

    item = await seed(h)
    vehicle = item.vehicles[0]
    async with AsyncSessionLocal() as session:
        exit_event = AccessEvent(vehicle_id=vehicle.id, person_id=item.person.id,
            registration_number=vehicle.registration_number, direction=AccessDirection.EXIT,
            decision=AccessDecision.GRANTED, confidence=1, occurred_at=item.now-timedelta(minutes=30),
            source="operator_reported_backfill", timing_classification=TimingClassification.UNKNOWN,
            raw_payload={"backfill": True})
        session.add(exit_event)
        await session.flush()
        await persist_historical_event_in_session(session, exit_event, idempotency_key=str(exit_event.id),
            evidence={"backfill": True}, session_input=HistoricalSessionInput(4, 30))
        state = (await session.get(Presence, item.person.id)).state
        assert state == PresenceState.EXITED
        assert await recovery.has_conflict(session, item.person, vehicle, item.now, presence=state)
        session.add(AuditLog(category="access_presence", action="access_event.operator_reported_exit",
            actor="synthetic operator", target_entity="AccessEvent", target_id=str(exit_event.id), outcome="success"))
        await session.flush()
        assert not await recovery.has_conflict(session, item.person, vehicle, item.now, presence=state)
        assert await recovery.has_conflict(session, item.person, item.vehicles[1], item.now, presence=state)
        await session.commit()
    observation = await plate_read(h, item)
    identity = await h.execute(observation)
    async with AsyncSessionLocal() as session:
        event = await session.get(AccessEvent, identity)
        assert event.decision == AccessDecision.GRANTED and event.direction == AccessDirection.ENTRY
        assert "missed_exit_recovery" not in event.raw_payload["direction_resolution"]
        state = (await session.get(Presence, item.person.id)).state
        assert await recovery.has_conflict(session, item.person, vehicle, datetime.now(UTC), presence=state)
    assert not await rows(MissedExitRecoveryAttempt)
    assert len(h.intents) == 1


async def test_refused_gate_is_not_a_previous_entry_but_uncertainty_still_blocks(h):
    from app.models.enums import MovementSagaState
    item = await seed(h, trip=False)
    vehicle = item.vehicles[0]
    async with AsyncSessionLocal() as session:
        presence = await session.get(Presence, item.person.id)
        presence.state = PresenceState.EXITED
        events = list(await session.scalars(select(AccessEvent).where(AccessEvent.person_id == item.person.id)))
        rejected = next(event for event in events if event.vehicle_id == vehicle.id)
        for event in events:
            if event.id != rejected.id:
                event.direction = AccessDirection.EXIT
        saga = MovementSagaRecord(source=rejected.source, idempotency_key=str(rejected.id),
            access_event_id=rejected.id, occurred_at=rejected.occurred_at, vehicle_id=vehicle.id,
            person_id=item.person.id, gate_command_required=True, decision=AccessDecision.GRANTED,
            direction=AccessDirection.ENTRY, admission_status="pending", state=MovementSagaState.RECONCILIATION_REQUIRED)
        session.add(saga)
        await session.flush()
        assert await recovery.has_conflict(session, item.person, vehicle, item.now, presence=presence.state)
        saga.admission_status, saga.state = "denied", MovementSagaState.FAILED
        await session.flush()
        assert not await recovery.has_conflict(session, item.person, vehicle, item.now, presence=presence.state)
        await session.commit()
    identity = await h.execute(await plate_read(h, item))
    async with AsyncSessionLocal() as session:
        retry = await session.get(AccessEvent, identity)
        assert retry.direction == AccessDirection.ENTRY and retry.decision == AccessDecision.GRANTED
        assert "missed_exit_recovery" not in retry.raw_payload["direction_resolution"]
    assert not await rows(MissedExitRecoveryAttempt)
    assert len(h.intents) == 1 and h.authorized == [identity]


async def test_ineligible_tracker_skips_full_settings_read(h, monkeypatch):
    item = await seed(h)
    full_config = AsyncMock(side_effect=AssertionError("Ignored tracker loaded full configuration"))
    monkeypatch.setattr(recovery, "get_runtime_config_for_session", full_config)
    await recovery.observe_tracker("device_tracker.other", {}, {})
    async with AsyncSessionLocal() as session:
        setting = await session.get(SystemSetting, "missed_exit_recovery_enabled")
        setting.value = {"plain": False}
        await session.commit()
    await recovery.observe_tracker(item.person.missed_exit_recovery_tracker_entity_id, {}, {})
    full_config.assert_not_awaited()


async def publish_original_observation(h, read):
    identity = uuid.UUID(read.raw_payload[LPR_INGEST_EVENT_PAYLOAD_KEY]["id"])
    async with AsyncSessionLocal() as session:
        ingest = await session.get(LprIngestEvent, identity)
        token = ingest.capture_token
    assert await h.ingest.complete_observation(identity, token, read.raw_payload[GATE_OBSERVATION_PAYLOAD_KEY])
    return identity


async def recovery_coordinator(h, monkeypatch):
    from app.services import access_events
    from app.services.access import recovery_evidence_lane

    monkeypatch.setattr(access_events.telemetry, "start_trace", lambda *args, **kwargs: Trace())
    monkeypatch.setattr(access_events, "get_runtime_config", h.current_runtime)
    monkeypatch.setattr(access_events, "is_maintenance_mode_active", AsyncMock(return_value=False))
    monkeypatch.setattr(recovery_evidence_lane, "get_runtime_config_for_session", h.runtime)
    service = access_events.AccessEventService()
    coordinator = await service._pipeline.acquire_coordinator()
    assert coordinator is not None
    service._recovery_evidence.changed()
    return service, coordinator


async def test_parked_phone_preserves_resident_order_while_another_vehicle_passes(h, monkeypatch, capsys):
    from app.models.access_pipeline import LprRecoveryBlockedRead, LprRecoveryWindow

    item = await stale_trip(h)
    async with AsyncSessionLocal() as session:
        independent = Person(display_name="Independent driver", is_active=True)
        vehicle = Vehicle(registration_number="OTHER90", owner=independent, is_active=True)
        session.add_all([independent, vehicle])
        await session.flush()
        session.add(Presence(person_id=independent.id, state=PresenceState.EXITED,
                             last_changed_at=item.now-timedelta(hours=1)))
        await session.commit()
    another = SimpleNamespace(vehicles=[vehicle])
    first = await publish_original_observation(h, await plate_read(h, item))
    sibling = await publish_original_observation(h, await plate_read(h, item, index=1))
    other = await publish_original_observation(h, await plate_read(h, another))
    entered, release = asyncio.Event(), asyncio.Event()
    original = location.wait_for_location

    async def slow_phone(refresh):
        entered.set()
        await release.wait()
        await fresh_fix(item)
        return await original(refresh)

    monkeypatch.setattr(location, "wait_for_location", slow_phone)
    monkeypatch.setattr(location, "get_gate_controller", lambda _: SimpleNamespace(
        current_state=AsyncMock(return_value=GateState.CLOSED)))
    async def inert_gate(intent):
        if intent.registration_number != vehicle.registration_number:
            return await h.execute_open(intent)
        # Retain a verified synthetic receipt so this ordinary entry can finish
        # without leaving an unresolved command to block the recovering resident.
        from test_support.access_scenarios import _persist_synthetic_verified_gate_receipt
        async with AsyncSessionLocal() as session:
            await intent.authorize_dispatch(session)
            event = await session.get(AccessEvent, uuid.UUID(intent.event_id))
        command_id, projection, _ = await _persist_synthetic_verified_gate_receipt(event,
            movement_saga_id=intent.movement_saga_id, reason=intent.reason)
        h.intents.append(intent)
        return GateCommandOutcome(intent=intent, accepted=True, state=GateState.OPENING,
            detail="Synthetic verified receipt", started_at=datetime.now(UTC), completed_at=datetime.now(UTC),
            admission_verified=True, command_id=command_id, target_receipts=projection["target_receipts"],
            reconciliation_required=False, delivery=CommandDelivery.ACCEPTED)

    monkeypatch.setattr(hardware, "get_gate_command_coordinator", lambda: SimpleNamespace(execute_open=inert_gate))
    service, coordinator = await recovery_coordinator(h, monkeypatch)
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        async with asyncio.timeout(12):
            await service._process_boundary(coordinator)
            await service._process_boundary(coordinator)
            await entered.wait()
            await service._process_boundary(coordinator)
            async with AsyncSessionLocal() as session:
                assert (await session.get(LprIngestEvent, first)).access_event_id is None
                assert (await session.get(LprIngestEvent, sibling)).access_event_id is None
                assert await session.get(LprRecoveryBlockedRead, sibling) is not None
                outside = await session.get(LprIngestEvent, other)
                assert outside.status == "succeeded"
                other_event = await session.get(AccessEvent, outside.access_event_id)
                other_plate = other_event.registration_number
                other_decision_ms = (outside.processed_at - outside.captured_at).total_seconds() * 1000
                assert other_event.decision == AccessDecision.GRANTED and other_event.direction == AccessDirection.ENTRY
                assert (await session.get(Presence, independent.id)).state == PresenceState.PRESENT
            independent_ms = 1000 * (loop.time() - started)
            release.set()
            while True:
                await service._process_boundary(coordinator)
                async with AsyncSessionLocal() as session:
                    recovered = await session.get(LprIngestEvent, first)
                    later = await session.get(LprIngestEvent, sibling)
                    if recovered.status == later.status == "succeeded":
                        recovered_event = await session.get(AccessEvent, recovered.access_event_id)
                        assert recovered_event.raw_payload["direction_resolution"]["missed_exit_recovery"]["method"] == "phone_automatic"
                        assert h.authorized == [recovered_event.id]
                        first_plate = recovered_event.registration_number
                        first_decision_ms = (recovered.processed_at - recovered.captured_at).total_seconds() * 1000
                        break
                await asyncio.sleep(.01)
            assert not await rows(LprRecoveryBlockedRead) and not await rows(LprRecoveryWindow)
            assert [intent.registration_number for intent in h.intents] == [other_plate, first_plate]
            with capsys.disabled():
                print("MIXED_RESIDENT_QUEUE " + json.dumps({
                    "reads": 3, "residents": 2, "independent_decision_ms": round(independent_ms, 1),
                    "all_processed_ms": round(1000 * (loop.time() - started), 1),
                    "independent_finished_before_phone_reply": True,
                    "same_owner_read_waited": True, "gate_provider": "inert",
                    "first": {"capture_to_decision_ms": round(first_decision_ms, 1),
                              "inert_gate_commands": sum(intent.registration_number == first_plate for intent in h.intents)},
                    "independent": {"capture_to_decision_ms": round(other_decision_ms, 1),
                                    "inert_gate_commands": sum(intent.registration_number == other_plate for intent in h.intents)},
                }))
    finally:
        release.set()
        await service._recovery_evidence.stop()
        await service._pipeline.release_coordinator(coordinator)


async def test_restart_recovers_parked_window_without_reissuing_phone_request(h, monkeypatch):
    item = await stale_trip(h)
    identity = await publish_original_observation(h, await plate_read(h, item))
    first, original = await recovery_coordinator(h, monkeypatch)
    try:
        await first._process_boundary(original)
    finally:
        await first._recovery_evidence.stop()
        await first._pipeline.release_coordinator(original)
    service, coordinator = await recovery_coordinator(h, monkeypatch)
    try:
        async with asyncio.timeout(8):
            while True:
                await service._process_boundary(coordinator)
                async with AsyncSessionLocal() as session:
                    if (await session.get(LprIngestEvent, identity)).status == "succeeded":
                        break
                await asyncio.sleep(.01)
        requests = [run for run in await rows(NotificationRun) if run.trigger_event == location.TRIGGER]
        assert len(requests) == 1 and requests[0].context[location.ORIGIN]["closed"]
        attempts = await rows(MissedExitRecoveryAttempt)
        assert len(attempts) == 1 and attempts[0].outcome == "awaiting_resident"
        assert not h.intents
    finally:
        await service._recovery_evidence.stop()
        await service._pipeline.release_coordinator(coordinator)


async def test_parked_decision_timeouts_consume_the_original_attempt_budget(h, monkeypatch):
    from app.models.access_pipeline import LprRecoveryWindow
    from app.services import access_events
    from app.services.access import recovery_evidence_lane
    from app.services.access.pipeline_contracts import MAX_PLATE_READ_PROCESSING_ATTEMPTS

    item = await stale_trip(h)
    identity = await publish_original_observation(h, await plate_read(h, item))
    service, coordinator = await recovery_coordinator(h, monkeypatch)
    try:
        await service._process_boundary(coordinator)
        assert await rows(LprRecoveryWindow)
        monkeypatch.setattr(access_events, "RECOVERY_FINALIZATION_TIMEOUT_SECONDS", .01)
        monkeypatch.setattr(recovery_evidence_lane, "collect_recovery_evidence", AsyncMock(return_value=None))
        never = asyncio.Event()

        async def stalled_commit(*args, **kwargs):
            await never.wait()

        monkeypatch.setattr(service, "_execute_frozen_window", stalled_commit)
        failures = 0
        async with asyncio.timeout(5):
            while await rows(LprRecoveryWindow):
                try:
                    await service._process_boundary(coordinator)
                except TimeoutError:
                    failures += 1
                await asyncio.sleep(.001)
        async with AsyncSessionLocal() as session:
            ingest = await session.get(LprIngestEvent, identity)
            assert ingest.status == "held" and ingest.terminal_reason == "processing_attempts_exhausted"
            assert ingest.attempt_count == failures == MAX_PLATE_READ_PROCESSING_ATTEMPTS
        assert not h.intents
    finally:
        await service._recovery_evidence.stop()
        await service._pipeline.release_coordinator(coordinator)


async def test_preexisting_sibling_window_can_still_accept_its_buffered_exact_read(h, monkeypatch):
    from app.models.access_pipeline import LprDebounceWindow, LprRecoveryBlockedRead, LprWindowMember

    item = await stale_trip(h)
    original = location.wait_for_location
    release, entered = asyncio.Event(), asyncio.Event()

    async def slow_phone(refresh):
        entered.set()
        await release.wait()
        await fresh_fix(item)
        return await original(refresh)

    monkeypatch.setattr(location, "wait_for_location", slow_phone)
    monkeypatch.setattr(location, "get_gate_controller", lambda _: SimpleNamespace(
        current_state=AsyncMock(return_value=GateState.CLOSED)))
    service, coordinator = await recovery_coordinator(h, monkeypatch)
    try:
        # A fuzzy sighting from another camera is a real open debounce window.
        fuzzy = await publish_original_observation(h, await plate_read(h, item, index=1,
            source="synthetic_sibling_camera", detected_plate="SYNP2"))
        await service._process_boundary(coordinator)
        async with AsyncSessionLocal() as session:
            early = await session.get(LprWindowMember, fuzzy)
            assert (await session.get(LprDebounceWindow, early.window_id)).state == "open"
            early_window = early.window_id
        await publish_original_observation(h, await plate_read(h, item))
        await service._process_boundary(coordinator)
        # Force the earlier window's quiet deadline due while recovery is waiting.
        async with AsyncSessionLocal() as session:
            open_window = await session.get(LprDebounceWindow, early_window)
            open_window.updated_at -= timedelta(minutes=2)
            await session.commit()
        exact = await publish_original_observation(h, await plate_read(h, item, index=1,
            source="synthetic_sibling_camera"))
        async with asyncio.timeout(10):
            while True:
                await service._process_boundary(coordinator)
                async with AsyncSessionLocal() as session:
                    window = await session.get(LprDebounceWindow, early_window)
                    if window.wait_for_recovery and (await session.get(LprRecoveryBlockedRead, exact)):
                        assert window.state == "open"
                        break
                await asyncio.sleep(.005)
            await entered.wait()
            release.set()
            while True:
                await service._process_boundary(coordinator)
                async with AsyncSessionLocal() as session:
                    if (await session.get(LprIngestEvent, exact)).status == "succeeded":
                        assert (await session.get(LprWindowMember, exact)).window_id == early_window
                        window = await session.get(LprDebounceWindow, early_window)
                        assert window.state == "completed" and window.member_count == 2
                        assert window.access_event_id == (await session.get(LprIngestEvent, fuzzy)).access_event_id
                        break
                await asyncio.sleep(.005)
    finally:
        release.set()
        await service._recovery_evidence.stop()
        await service._pipeline.release_coordinator(coordinator)

async def test_identity_confirmation_survives_gate_outcomes_but_requires_a_decision(h):
    item = await seed(h, arrival_age=0)
    event_id = await h.execute(await plate_read(h, item))
    async with AsyncSessionLocal() as session:
        attempt = await session.scalar(select(MissedExitRecoveryAttempt).where(MissedExitRecoveryAttempt.event_id == event_id))
        for outcome in ("pending_verification", "verified", "rejected", "expired", "denied", "revoked"):
            attempt.outcome = outcome
            await session.flush()
            admin = await activity_detail(session, event_id, admin=True)
            family = await activity_detail(session, event_id, admin=False)
            established = outcome in {"pending_verification", "verified", "rejected"}
            assert any("Phone location" in step.text for step in admin["activity"].steps) == established
            assert any(step.text == "The return was confirmed." for step in family["activity"].steps) == established
            assert "phone" not in str(family).lower()
        attempt.outcome, attempt.timeline = "verified", []
        await session.flush()
        admin = await activity_detail(session, event_id, admin=True)
        assert not any("Phone location" in step.text for step in admin["activity"].steps)
        await session.rollback()
