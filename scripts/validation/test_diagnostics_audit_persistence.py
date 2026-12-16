"""Bounded diagnostic batches and mandatory audit transactions on isolated PostgreSQL."""
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select

from app.db.session import AsyncSessionLocal, engine
from app.models import AuditLog, GateStateObservation, Person, TelemetrySpan, TelemetryTrace
from app.services import automations as automation_owner
from app.services import home_assistant as ha_owner
from app.services import telemetry as telemetry_owner

pytest_plugins = ('test_recovery_boundaries',)
pytestmark = pytest.mark.asyncio


async def count(model):
    async with AsyncSessionLocal() as session:
        return await session.scalar(select(func.count()).select_from(model))


async def test_admin_plate_timings_compare_first_exact_same_event_including_probe_wait(isolated_resources, monkeypatch):
    import httpx
    from fastapi import FastAPI
    from app.api.dependencies import current_user
    from app.api.v1 import diagnostics
    from app.models import LprIngestEvent, Vehicle
    from app.modules.lpr.ubiquiti import UbiquitiLprAdapter
    from app.services.lpr_timing import (
        LprTimingRecorder, extract_unifi_protect_track_observations, unifi_protect_timing_fields,
    )
    from app.services.unifi_protect_contracts import ProtectEvidenceGeneration, ProtectWorkValidity

    start = datetime(2026, 12, 1, tzinfo=UTC)
    async with AsyncSessionLocal() as session:
        session.add(Vehicle(registration_number="ab12 cde"))
        session.add_all([
            LprIngestEvent(idempotency_key=f"older-{i}", source="ubiquiti", registration_number="ABC",
                           captured_at=start - timedelta(minutes=i), received_at=start)
            for i in range(501)
        ])
        await session.commit()
    recorder = LprTimingRecorder()
    monkeypatch.setattr(diagnostics, "get_lpr_timing_recorder", lambda: recorder)

    async def webhook(identity, plate="AB12CDE", seconds=3):
        read = UbiquitiLprAdapter().to_plate_read({"alarm": {"triggers": [{
            "key": "license_plate_unknown", "eventId": identity, "value": plate,
            "sourceEvent": {"camera": "gate", "smartDetectTypes": ["licensePlate"]},
        }]}})
        await recorder.record_webhook_plate(read, received_at=start + timedelta(seconds=seconds))

    await webhook("arrival")
    await webhook("arrival", seconds=8)
    await webhook("no-match")
    await webhook("unknown", "XX22XXX")
    await webhook("conflict")
    await webhook("conflict", "XX22XXX")
    for camera, identity, plate, seconds in [
        ("other", "arrival", "AB12CDE", 0), ("gate", "different", "AB12CDE", 0),
        ("gate", "arrival", "AB12", 0), ("gate", "arrival", "AB12CDE", 1),
        ("gate", "arrival", "AB12CDE", 5),
    ]:
        event_obj = SimpleNamespace(id=identity, camera_id=camera, license_plate=plate)
        await recorder.record_unifi_protect_message(
            SimpleNamespace(new_obj=event_obj, changed_data={"modelKey": "event"}),
            received_at=start + timedelta(seconds=seconds))
    generation = ProtectEvidenceGeneration()
    rows = extract_unifi_protect_track_observations(
        {"payload": [{"licensePlate": "AB12CDE"}]}, context=unifi_protect_timing_fields(event_obj, start),
        received_at=start + timedelta(seconds=4))
    await recorder.record_observations(tuple(rows), ProtectWorkValidity(generation.stamp()))

    app = FastAPI()
    app.include_router(diagnostics.router)
    user = SimpleNamespace(role="standard")
    app.dependency_overrides[current_user] = lambda: user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://synthetic") as client:
        assert (await client.get("/lpr-timing")).status_code == 403
        assert (await client.delete("/lpr-timing")).status_code == 403
        user.role = "admin"
        response = (await client.get("/lpr-timing?limit=1")).raise_for_status().json()
        assert len(response["observations"]) == 1
        assert response["corrections"]["webhooks_sampled"] == 500
        assert response["corrections"]["checked"] == 0
        assert response["corrections"]["median_websocket_confirmation_ms"] is None
        result = response["comparison"]
        assert (result["webhook_events"], result["conflicting_webhooks"], result["registered_events"]) == (4, 1, 2)
        assert result["websocket"] == {"matches": 1, "missing": 1, "conflicting": 1, "earlier": 1,
                                      "at_least_one_second_earlier": 1, "median_lead_ms": 2000}
        assert result["track_lookup"]["median_lead_ms"] == -1000
        generation.invalidate()
        assert (await client.get("/lpr-timing")).json()["comparison"]["track_lookup"]["matches"] == 0
        assert (await client.delete("/lpr-timing")).status_code == 204
        cleared = (await client.get("/lpr-timing")).json()
        assert cleared["comparison"]["registered_events"] == 0
        assert cleared["corrections"] == response["corrections"]


async def test_actual_writer_batches_fifo_rows_and_audit_is_independent(isolated_resources):
    service = telemetry_owner.TelemetryService()
    inserted = []

    def observe(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.startswith('INSERT INTO telemetry_'):
            inserted.append(statement.split()[2])

    event.listen(engine.sync_engine, 'before_cursor_execute', observe)
    try:
        await service.start()
        now = datetime.now(UTC)
        for number in range(250):
            service.enqueue_span(TelemetrySpan(span_id=f'{number:016x}', trace_id=f'{number:032x}',
                name=f'Synthetic span {number}', category='fixture', started_at=now, step_order=number))
        await service.flush()
        assert await count(TelemetrySpan) == 250
        assert len(inserted) == 3
        assert engine.pool.checkedout() == 0
        assert service.status()['retained_records'] == service.status()['retained_serialized_bytes'] == 0
        await service.stop()
        # Diagnostic intake is closed; mandatory audit still awaits a real commit.
        service.enqueue_trace(TelemetryTrace(trace_id='a'*32, name='Dropped', category='fixture', started_at=now))
        await telemetry_owner.record_audit_log(category='fixture', action='fixture.mandatory', actor='Fixture')
        assert await count(AuditLog) == 1 and await count(TelemetryTrace) == 0
        assert service.status()['dropped_records'] == {'not_started_or_stopping': 1}
    finally:
        event.remove(engine.sync_engine, 'before_cursor_execute', observe)
        await service.stop()


async def test_gate_observation_and_audit_roll_back_and_commit_together(isolated_resources, monkeypatch):
    service = ha_owner.HomeAssistantIntegrationService(client=SimpleNamespace())
    original = ha_owner.write_audit_log
    hints = []

    async def hint(event_type, payload):
        assert engine.pool.checkedout() == 0
        hints.append((event_type, payload))

    monkeypatch.setattr(telemetry_owner.event_bus, 'publish', hint)

    async def fail(session, **kwargs):
        await original(session, **kwargs)
        await session.flush()
        raise RuntimeError('synthetic mandatory audit failure')

    monkeypatch.setattr(ha_owner, 'write_audit_log', fail)
    values = dict(previous_state='closed', last_changed=datetime.now(UTC).isoformat(), source='fixture')
    with pytest.raises(RuntimeError, match='synthetic mandatory'):
        await service._record_gate_state_observation('fixture.gate', 'Fixture', 'open', **values)
    assert await count(GateStateObservation) == await count(AuditLog) == 0
    assert hints == []
    monkeypatch.setattr(ha_owner, 'write_audit_log', original)
    await service._record_gate_state_observation('fixture.gate', 'Fixture', 'open', **values)
    await service._record_gate_state_observation('fixture.gate', 'Fixture', 'open', **values)
    assert await count(GateStateObservation) == await count(AuditLog) == 1
    assert len(hints) == 1 and hints[0][0] == 'audit.log.created'
    assert hints[0][1]['action'] == 'gate.state_changed'


async def test_unmatched_trigger_audit_joins_actual_reservation_transaction(isolated_resources, monkeypatch):
    service = automation_owner.AutomationService()
    reserve, write = automation_owner.reserve_trigger, automation_owner.write_audit_log
    marker_id = uuid.uuid4()
    seen = []
    hints = []

    async def hint(event_type, payload):
        assert engine.pool.checkedout() == 0
        hints.append((event_type, payload))

    monkeypatch.setattr(telemetry_owner.event_bus, "publish", hint)

    async def reserved(session, *args, **kwargs):
        identities = await reserve(session, *args, **kwargs)
        assert identities == []
        seen.append(await session.scalar(select(func.pg_backend_pid())))
        session.add(Person(id=marker_id, first_name='Synthetic', last_name='Transaction marker', display_name='Synthetic transaction marker',
                           garage_door_entity_ids=[]))
        return identities

    async def audit(session, **kwargs):
        seen.append(await session.scalar(select(func.pg_backend_pid())))
        await write(session, **kwargs)
        await session.flush()
        raise RuntimeError('synthetic unmatched audit failure')

    monkeypatch.setattr(automation_owner, 'reserve_trigger', reserved)
    monkeypatch.setattr(automation_owner, 'write_audit_log', audit)
    monkeypatch.setattr(service.dispatcher, 'wake', lambda: None)
    with pytest.raises(RuntimeError, match='synthetic unmatched'):
        await service.fire_trigger('fixture.unmatched', source='fixture', origin_id=str(uuid.uuid4()))
    assert seen[0] == seen[1]
    assert await count(Person) == await count(AuditLog) == 0
    assert hints == []
    monkeypatch.setattr(automation_owner, 'write_audit_log', write)
    assert await service.fire_trigger('fixture.unmatched', source='fixture', origin_id=str(uuid.uuid4())) == []
    assert await count(Person) == await count(AuditLog) == 1
    assert len(hints) == 1 and hints[0][0] == "audit.log.created"
    assert hints[0][1]["action"] == "automation_trigger.unmatched"


@pytest.mark.parametrize("scope", ["full", "telemetry"])
async def test_purge_records_database_before_files_and_truthful_partial_results(isolated_resources, tmp_path, monkeypatch, scope):
    from app.api.v1.telemetry import purge_telemetry, TelemetryPurgeRequest
    from app.models import ActionConfirmation, User
    from app.models.enums import UserRole
    from app.services.action_confirmations import create_action_confirmation
    from app.services import telemetry_purge as owner

    monkeypatch.setattr(owner, "settings", SimpleNamespace(data_dir=tmp_path, workspace_dir=tmp_path, log_dir=tmp_path / "logs"))
    logs = tmp_path / "logs"
    logs.mkdir()
    artifacts = tmp_path / "telemetry-artifacts"
    artifacts.mkdir()
    (artifacts / "test.jpg").write_bytes(b"image")
    log = logs / "test.log"
    log.write_bytes(b"entry")
    other = tmp_path / "unrelated"
    other.write_bytes(b"preserved")
    (logs / "linked").symlink_to(other)
    async with AsyncSessionLocal() as session:
        user = User(username=uuid.uuid4().hex, full_name="Synthetic", password_hash="unused", role=UserRole.ADMIN)
        session.add(user)
        await session.flush()
        request = await create_action_confirmation(session, user=user, action="telemetry.purge", payload={"scope": scope})
        original = owner.clear_files
        observations = []
        def clear(root, *, truncate):
            observations.append(not session.in_transaction())
            return original(root, truncate=truncate)
        monkeypatch.setattr(owner, "clear_files", clear)
        result = await purge_telemetry(user, session, TelemetryPurgeRequest(scope=scope, confirmation_token=request["confirmation_token"]))
        assert all(observations) and not (artifacts / "test.jpg").exists()
        assert other.read_bytes() == b"preserved"
        assert result["status"] == ("partial" if scope == "full" else "purged")
        assert result["failed"]["log_files"] == int(scope == "full")
        assert result["deleted"]["artifact_files"] == 1
        assert log.read_bytes() == (b"" if scope == "full" else b"entry")
        if scope == "telemetry":
            assert result["deleted"]["audit_logs"] == 0 < result["deleted"]["audit_logs_preserved"]
    async with AsyncSessionLocal() as session:
        receipt = await session.get(ActionConfirmation, uuid.UUID(request["confirmation_id"]))
        assert receipt.outcome == result["status"]
        reports = (await session.scalars(select(AuditLog).where(AuditLog.target_id == request["confirmation_id"]))).all()
        assert {row.action for row in reports} == {"telemetry.purge.database", "telemetry.purge"}
        assert next(row for row in reports if row.action == "telemetry.purge").metadata_["failed"] == result["failed"]
