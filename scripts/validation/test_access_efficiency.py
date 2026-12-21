"""Repeatable access/auth read and matching workloads in the isolated DB only."""
from test_recovery_boundaries import isolated_resources as isolated_resources

import asyncio
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import statistics
import time
import tracemalloc
import uuid
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event as sql_event, literal, select

from app.db.session import AsyncSessionLocal, engine
from app.models import AccessEvent, Person, Presence, User, Vehicle
from app.models.enums import AccessDecision, AccessDirection, PresenceState, UserRole
from app.modules.lpr.base import PlateRead
from app.services.access.movement_history import latest_confirmed_movement
from app.services.access.evidence import AccessEvidenceResolver
from app.services.access.reads import GATE_OBSERVATION_PAYLOAD_KEY
from app.services.access_events import AccessEventService
from app.services.auth import _encode_jwt, authenticate_token, serialize_user
from app.services.resident_recovery import has_conflict
from app.services.directory.reads import list_people
from app.services.settings import DEFAULT_DYNAMIC_SETTINGS, runtime_config_from_values
from scripts.benchmarks.evidence import plan_nodes, write_evidence
from app.main import auth_guard
from starlette.requests import Request

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 10, 14, 12, tzinfo=UTC)
WARMUPS, SAMPLES = 2, 7
BLOB = "data:image/jpeg;base64," + "A"*65536


class Trace:
    trace_id = "synthetic-efficiency"
    def start_span(self, *_, **__):
        return self
    def finish(self, *_, **__):
        pass


def materialization(session):
    photos = payloads = 0
    for row in session.identity_map.values():
        for field in ("profile_photo_data_url", "vehicle_photo_data_url"):
            value = row.__dict__.get(field)
            if isinstance(value, str):
                photos += len(value.encode())
        payload = row.__dict__.get("raw_payload")
        if isinstance(payload, dict):
            payloads += len(str(payload.get("unused") or "").encode())
    return {"orm_instances": len(session.identity_map), "unused_photo_scalar_utf8_bytes": photos,
        "unused_payload_scalar_utf8_bytes": payloads}


async def measure(operation):
    for _ in range(WARMUPS):
        await operation()
    elapsed, peaks, counts, outputs = [], [], [], []
    captured = []
    def capture(_connection, _cursor, sql, parameters, _context, _many):
        captured.append((sql, parameters))
    sql_event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        for _ in range(SAMPLES):
            captured.clear()
            tracemalloc.start()
            started = time.perf_counter()
            output = await operation()
            elapsed.append((time.perf_counter()-started)*1000)
            peaks.append(tracemalloc.get_traced_memory()[1])
            tracemalloc.stop()
            counts.append(len(captured))
            outputs.append(output)
        statements = list(captured)
    finally:
        sql_event.remove(engine.sync_engine, "before_cursor_execute", capture)
        if tracemalloc.is_tracing():
            tracemalloc.stop()
    assert all(output == outputs[0] for output in outputs)
    return {"output": outputs[0], "p50_ms": statistics.median(elapsed),
        "p95_ms": statistics.quantiles(elapsed, n=20, method="inclusive")[18],
        "samples_ms": elapsed, "query_counts": counts, "python_peak_bytes": peaks,
        "json_utf8_bytes": len(json.dumps(outputs[0], sort_keys=True).encode())}, statements


async def plans(statements):
    retained = []
    async with engine.connect() as connection:
        for index, (sql, parameters) in enumerate(statements):
            if not sql.lstrip().lstrip("(").lstrip().upper().startswith(("SELECT", "WITH T AS MATERIALIZED")):
                continue
            actual = await connection.exec_driver_sql("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, parameters)
            name = f"iacs_efficiency_{uuid.uuid4().hex}"
            await connection.exec_driver_sql("SET LOCAL plan_cache_mode = force_generic_plan")
            await connection.exec_driver_sql(f"PREPARE {name} AS {sql}")
            try:
                supplied = ",".join(str(literal(str(value) if isinstance(value, uuid.UUID) else value).compile(dialect=engine.dialect,
                    compile_kwargs={"literal_binds": True})) for value in parameters)
                arguments = f"({supplied})" if parameters else ""
                generic = await connection.exec_driver_sql(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) EXECUTE {name}{arguments}")
                retained.append({"sql": sql, "parameters": [str(value) for value in parameters],
                    "actual_plan": actual.scalar_one(), "generic_plan": generic.scalar_one()})
            except BaseException:
                await connection.rollback()
                raise
            finally:
                await connection.exec_driver_sql(f"DEALLOCATE {name}")
        await connection.rollback()
    return retained


@pytest.mark.parametrize("size", [16, 2000])
async def test_same_plate_confirmed_directly_and_after_stream_update(isolated_resources, tmp_path, size):
    from functools import partial
    from test_access_pipeline import SyntheticPlateTrack
    from app.services.access.plate_correction import correct_unmatched_plate
    from app.services.access.plate_matching import has_plate_extension
    from app.services.access.reads import KNOWN_VEHICLE_PLATE_MATCH_PAYLOAD_KEY
    from app.services.durable_work import WorkWake

    async with AsyncSessionLocal() as session:
        session.add_all([Vehicle(registration_number="SYNTH01" if not i else f"ZZ{i:05}") for i in range(size)])
        await session.commit()
    runtime = runtime_config_from_values({key: default for key, (_, default, _) in DEFAULT_DYNAMIC_SETTINGS.items()})
    wake = WorkWake()
    wake.connected = True
    worker = AccessEventService(wake=wake)
    request = SyntheticPlateTrack().request
    samples = {}
    for assisted in (False, True):
        async def operation():
            track = SyntheticPlateTrack()
            track.request = request
            async def frames(request, *, deadline):
                track.requests.append(request)
                if assisted and len(track.requests) == 1:
                    asyncio.get_running_loop().call_soon(track.pending.observe, "SYNTH01", datetime.now(UTC))
                    return ()
                return track.frames
            track.plate_frames = frames
            result, check = await correct_unmatched_plate(
                track.webhook(), track, runtime, received_at=datetime.now(UTC), wake=wake.set,
                wait_if_idle=partial(worker._wait_for_plate_update, 1, runtime),
            )
            assert check.outcome == "corrected" and check.websocket_recheck == assisted
            assert track.requests == [track.request] * (1 + assisted)
            return result.raw_payload[KNOWN_VEHICLE_PLATE_MATCH_PAYLOAD_KEY]

        measurements, queries = await measure(operation)
        samples["assisted" if assisted else "direct"] = {
            "measurements": measurements, "track_requests": 1 + assisted, "query_plans": await plans(queries),
        }
    assert samples["direct"]["measurements"]["output"] == samples["assisted"]["measurements"]["output"]
    for prefix, expected in (("SYN", True), ("XYZ", False)):
        async def check_prefix():
            async with AsyncSessionLocal() as session:
                return await has_plate_extension(session, prefix)
        measurements, queries = await measure(check_prefix)
        assert measurements["output"] is expected and len(queries) == 1
        query, = await plans(queries)
        if size == 2000:
            for plan in ("actual_plan", "generic_plan"):
                assert any(n.get("Index Name") == "ix_vehicles_normalized_plate" and n["Actual Rows"] <= 1
                           for n in plan_nodes(query[plan]))
        samples[prefix] = {"measurements": measurements, "query_plan": query}
    write_evidence(tmp_path / f"plate-assist-{size}.json", {"vehicles": size, **samples})


@pytest.mark.parametrize("size", [16, 2000])
async def test_access_auth_and_matching_workload(isolated_resources, tmp_path, size):
    runtime = runtime_config_from_values({key: default for key, (_, default, _) in DEFAULT_DYNAMIC_SETTINGS.items()})
    async with AsyncSessionLocal() as session:
        people = [Person(id=uuid.UUID(int=i+1000), first_name="Synthetic", last_name=str(i), display_name=f"Synthetic {i}",
            profile_photo_data_url=BLOB, created_at=NOW, updated_at=NOW) for i in range(size//2)]
        session.add_all(people)
        await session.flush()
        vehicles = [Vehicle(id=uuid.UUID(int=i+10000), person_id=people[i//2].id, registration_number=f"AA{i:04}Z",
            vehicle_photo_data_url=BLOB, created_at=NOW, updated_at=NOW) for i in range(size)]
        session.add_all(vehicles)
        await session.flush()
        session.add_all([Presence(person_id=person.id, state=PresenceState.EXITED) for person in people])
        session.add_all([AccessEvent(id=uuid.UUID(int=i+100000), person_id=vehicle.person_id, vehicle_id=vehicle.id,
            registration_number=vehicle.registration_number, direction=AccessDirection.EXIT, decision=AccessDecision.GRANTED,
            confidence=1, source="synthetic-live", occurred_at=NOW-timedelta(minutes=i+1), raw_payload={"unused": "x"*65536})
            for i, vehicle in enumerate(vehicles)])
        user = User(id=uuid.UUID(int=900), username="synthetic-efficiency", full_name="Synthetic User", password_hash="unused",
            profile_photo_data_url=BLOB, role=UserRole.ADMIN, is_active=True, auth_session_version=1, created_at=NOW, updated_at=NOW)
        session.add(user)
        await session.commit()
    token = _encode_jwt({"sub": str(user.id), "ver": 1, "exp": int(datetime.now(UTC).timestamp())+3600, "jti": "synthetic-efficiency"})
    resolver, worker = AccessEvidenceResolver(runtime), AccessEventService()
    known = vehicles[0].registration_number
    def read(plate=known, gate="open"):
        return PlateRead(plate, 1, "synthetic-live", NOW, {GATE_OBSERVATION_PAYLOAD_KEY: {"state": gate}})
    async def lookup(plate=known):
        async with AsyncSessionLocal() as session:
            row = await resolver._lookup_active_vehicle(session, read(plate), Trace())
            return {"identity": (str(row.id), str(row.person_id), row.owner.display_name) if row else None,
                **materialization(session)}
    async def historical_lookup():
        from app.services.restart_backfill import MissedAccessEventBackfillService
        async with AsyncSessionLocal() as session:
            row = await MissedAccessEventBackfillService()._lookup_vehicle(session, known)
            return {"identity": (str(row.id), str(row.person_id), row.owner.display_name) if row else None,
                **materialization(session)}
    async def probe(gate):
        result = await resolver.prepare_camera_evidence(read(gate=gate), read(gate=gate), None, Trace())
        assert result is None
        return {"camera_required": False}
    async def authentication():
        async with AsyncSessionLocal() as session:
            row = await authenticate_token(session, token)
            return {"user": serialize_user(row), **materialization(session)}
    async def middleware_authentication():
        request = Request({"type": "http", "method": "GET", "path": "/api/v1/settings", "headers": [(b"authorization", f"Bearer {token}".encode())], "query_string": b""})
        async def next_request(current):
            row = current.state.user
            return {"user": serialize_user(row), "unused_photo_scalar_utf8_bytes": len((row.__dict__.get("profile_photo_data_url") or "").encode())}
        return await auth_guard(request, next_request)
    async def predecessor():
        async with AsyncSessionLocal() as session:
            row = await latest_confirmed_movement(session, person=people[0], vehicle=vehicles[0], before=NOW)
            return {"id": str(row.id), "direction": row.direction.value, **materialization(session)}
    async def return_check():
        async with AsyncSessionLocal() as session:
            state = await resolver._presence_state_for_person(session, people[0])
            return await has_conflict(session, people[0], vehicles[0], NOW, presence=state)
    async def matching(plate):
        return {"match": await worker._known_vehicle_match((plate,), runtime.lpr_similarity_threshold)}
    async def ui_read():
        async with AsyncSessionLocal() as session:
            page = await list_people(session, limit=25)
            return page.model_dump(mode="json")
    async def concurrent_ui():
        return await asyncio.gather(*(ui_read() for _ in range(4)))
    operations = {"known_photo_identity": lambda: lookup(), "historical_identity": historical_lookup, "unknown_identity": lambda: lookup("ZZZZZZZ"),
        "no_camera_open_probe": lambda: probe("open"), "no_camera_closed_absent_probe": lambda: probe("closed"),
        "authentication": authentication, "middleware_authentication": middleware_authentication, "live_predecessor_person_or_vehicle": predecessor,
        "return_check": return_check, "exact_matching": lambda: matching(known), "unknown_fuzzy_matching": lambda: matching("ZZZZZZZ"),
        "ocr_fuzzy_matching": lambda: matching("A00000Z"), "concurrent_ui_reads": concurrent_ui}
    measurements, query_plans = {}, {}
    for name, operation in operations.items():
        measurements[name], queries = await measure(operation)
        if name in {"exact_matching", "unknown_fuzzy_matching", "ocr_fuzzy_matching"}:
            # Replay the two read-only SQL shapes outside timed samples to count
            # the registrations transferred by the exact and fallback stages.
            async with engine.connect() as connection:
                returned = []
                for sql, params in queries:
                    returned.extend((await connection.exec_driver_sql(sql, params)).scalars())
            output = measurements[name]["output"]
            output.update(registration_rows=len(returned), registration_scalar_utf8_bytes=sum(len(row.encode()) for row in returned))
            measurements[name]["json_utf8_bytes"] = len(json.dumps(output, sort_keys=True).encode())
            if name == "unknown_fuzzy_matching":
                assert output["match"] is None and not returned
            elif name == "ocr_fuzzy_matching":
                assert output["match"]["registration_number"] == known and len(returned) < size
        if name == "historical_identity":
            assert measurements[name]["output"] == measurements["known_photo_identity"]["output"]
        if name == "return_check":
            assert measurements[name]["output"] is False and len(queries) == 2
        if name in {"known_photo_identity", "historical_identity", "live_predecessor_person_or_vehicle", "return_check", "exact_matching", "unknown_fuzzy_matching", "ocr_fuzzy_matching"}:
            query_plans[name] = await plans(queries)
    artifact = Path(tmp_path)/f"access-efficiency-{size}.json"
    write_evidence(artifact, {"dataset": {"people": size//2, "vehicles": size, "events": size, "photo_scalar_bytes_each": len(BLOB.encode())},
        "warmups": WARMUPS, "samples": SAMPLES, "concurrent_ui_reads": 4, "measurements": measurements, "query_plans": query_plans,
        "limits": "Synthetic read/substep timings with tracemalloc enabled; seven samples give coarse p95. Scalar UTF-8 and JSON sizes are proxies, not database wire bytes/RSS. Concurrent UI reads do not parallelize access processing."})
    if size == 2000:
        for query in query_plans["live_predecessor_person_or_vehicle"]:
            for kind in ("actual_plan", "generic_plan"):
                seeks = [node for node in plan_nodes(query[kind])
                    if str(node.get("Index Name", "")).startswith("ix_access_events_live_")]
                assert len(seeks) == 2
                assert all(node["Actual Rows"] <= 1 and node.get("Rows Removed by Filter", 0) == 0 for node in seeks)
                conditions = [node.get("Index Cond", "") for node in seeks]
                assert any("person_id" in condition and "occurred_at" in condition for condition in conditions)
                assert any("vehicle_id" in condition and "occurred_at" in condition for condition in conditions)
    print("ACCESS_EFFICIENCY_ARTIFACT", artifact)


async def test_pending_admission_seeks_partial_index_through_completed_history(isolated_resources, tmp_path):
    from app.services.resident_recovery import blockers

    async with engine.begin() as connection:
        await connection.exec_driver_sql("""
            INSERT INTO movement_sagas (id, idempotency_key, source, state, occurred_at, gate_command_required,
                presence_committed, reconciliation_required, intent_payload, decision_payload, state_history, admission_status)
            SELECT gen_random_uuid(), 'index-fixture-' || i, 'synthetic', 'COMPLETED', clock_timestamp(),
                false, true, false, '{}', '{}', '[]', 'verified' FROM generate_series(1, 10000) AS i
        """)
        pending = (await connection.exec_driver_sql("""
            INSERT INTO movement_sagas (id, idempotency_key, source, state, occurred_at, gate_command_required,
                presence_committed, reconciliation_required, intent_payload, decision_payload, state_history, admission_status)
            VALUES (gen_random_uuid(), 'index-fixture-pending', 'synthetic', 'PHYSICAL_COMMAND_PENDING', clock_timestamp(),
                true, false, false, '{}', '{}', '[]', 'pending') RETURNING id
        """)).scalar_one()
        await connection.exec_driver_sql("ANALYZE movement_sagas")
    captured = []
    def capture(_connection, _cursor, sql, parameters, _context, _many):
        if "FROM movement_sagas" in sql:
            captured.append((sql, parameters))

    sql_event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        async with AsyncSessionLocal() as session:
            assert await blockers(session) == "unresolved_entry"
            assert await blockers(session, exclude_saga_id=pending) is None
    finally:
        sql_event.remove(engine.sync_engine, "before_cursor_execute", capture)
    assert len(captured) == 2
    measured = await plans(captured)
    for case, (sql, parameters), selected in zip(measured, captured, (1, 0), strict=True):
        for kind in ("actual_plan", "generic_plan"):
            seeks = [node for node in plan_nodes(case[kind]) if node.get("Index Name") == "ix_movement_sagas_pending_admission"]
            assert len(seeks) == 1 and seeks[0]["Actual Rows"] == selected
            assert seeks[0].get("Rows Removed by Filter", 0) <= 1
        # Compare the same captured query and rows to a forced sequential scan.
        async with engine.begin() as connection:
            for strategy in ("enable_indexscan", "enable_indexonlyscan", "enable_bitmapscan"):
                await connection.exec_driver_sql(f"SET LOCAL {strategy} = off")
            baseline = await connection.exec_driver_sql("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, parameters)
            case["sequential_reference_plan"] = baseline.scalar_one()
            scans = [node for node in plan_nodes(case["sequential_reference_plan"]) if node.get("Relation Name") == "movement_sagas"]
            assert len(scans) == 1 and scans[0]["Actual Rows"] == selected
            if selected == 0:
                assert scans[0].get("Rows Removed by Filter", 0) == 10001
    artifact = Path(tmp_path) / "pending-admission-index.json"
    write_evidence(artifact, {"completed": 10000, "pending": 1, "query_plans": measured})
    print("ACCESS_EFFICIENCY_ARTIFACT", artifact)


@pytest.mark.parametrize("size", [16, 2000])
async def test_visitor_lookup_workload(isolated_resources, tmp_path, size):
    from app.models import VisitorPass
    from app.models.enums import VisitorPassStatus, VisitorPassType
    from app.services.visitor_passes import get_visitor_pass_service

    async with AsyncSessionLocal() as session:
        session.add_all(VisitorPass(
            id=uuid.UUID(int=i+1), visitor_name="Synthetic visitor",
            pass_type=VisitorPassType.ONE_TIME, status=VisitorPassStatus.SCHEDULED,
            expected_time=NOW+timedelta(hours=i), window_minutes=30,
            number_plate=f"VP{i:06}",
        ) for i in range(size))
        await session.commit()

    async def lookup():
        async with AsyncSessionLocal() as session:
            match = await get_visitor_pass_service().find_arrival_candidate(
                session, occurred_at=NOW, registration_number="VP000000")
            return str(match.id) if match else None

    measurements, queries = await measure(lookup)
    assert measurements["output"] == str(uuid.UUID(int=1))
    write_evidence(tmp_path / f"visitor-lookup-{size}.json", {
        "dataset": {"passes": size}, "measurements": measurements, "query_plans": await plans(queries),
    })


@pytest.mark.parametrize("size", [16, 10000])
async def test_completion_reservation_workload(isolated_resources, tmp_path, size):
    from app.models import AccessCompletionWork
    from app.services.access.completion_contracts import ExternalCompletionOrigin
    from app.services.access.completion_store import reserve_external_completion_in_session

    identity = uuid.UUID(int=1)
    async with engine.begin() as connection:
        await connection.exec_driver_sql("""
            INSERT INTO access_events(id,registration_number,direction,decision,confidence,source,occurred_at,timing_classification)
            SELECT md5('terminal-'||g)::uuid,'SYN'||g,'ENTRY','GRANTED',1,'synthetic',now(),'UNKNOWN'
            FROM generate_series(1,$1::integer) g
        """, (size,))
        await connection.exec_driver_sql("""
            INSERT INTO access_completion_work(id,event_id,stage,origin,readiness,state,due_at,attempt_count,result)
            SELECT gen_random_uuid(),id,'snapshot','{}','committed_decision','succeeded',now(),1,'{}'
            FROM access_events
        """)
        await connection.exec_driver_sql("ANALYZE access_completion_work")
    async with AsyncSessionLocal() as session:
        session.add(AccessEvent(id=identity, registration_number="SYNTH", direction=AccessDirection.ENTRY,
            decision=AccessDecision.GRANTED, confidence=1, source="synthetic", occurred_at=NOW, raw_payload={}))
        await session.commit()

    async def reserve():
        async with AsyncSessionLocal() as session:
            await reserve_external_completion_in_session(session, event_id=identity,
                origin=ExternalCompletionOrigin(observation_id=uuid.UUID(int=2), observed_at=NOW))
            rows = await session.execute(select(AccessCompletionWork.stage, AccessCompletionWork.state,
                AccessCompletionWork.readiness, AccessCompletionWork.outcome, AccessCompletionWork.result)
                .where(AccessCompletionWork.event_id == identity).order_by(AccessCompletionWork.stage))
            return [list(row) for row in rows]

    measurements, queries = await measure(reserve)
    assert len(measurements["output"]) == 4
    # Re-run only these fixture inserts inside a transaction rolled back on close.
    inserts = [(sql, parameters) for sql, parameters in queries
               if sql.startswith("INSERT INTO access_completion_work")]
    assert len(inserts) == 1
    write_plans = []
    async with engine.connect() as connection:
        for sql, parameters in inserts:
            result = await connection.exec_driver_sql("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, parameters)
            write_plans.append({"sql": sql, "plan": result.scalar_one()})
    write_evidence(tmp_path / f"completion-{size}.json", {
        "dataset": {"completed": size}, "measurements": measurements, "inserts": len(inserts),
        "insert_plans": write_plans, "query_plans": await plans(queries),
    })


@pytest.mark.parametrize("size", [16, 10000])
async def test_selected_garage_workload(isolated_resources, tmp_path, size):
    from app.services.access.event_reads import automatic_garages
    identity = uuid.UUID(int=12)
    async with engine.begin() as connection:
        await connection.exec_driver_sql("""
            INSERT INTO access_device_command_records
                (id,target_device_id,device_key,action,intent_id,idempotency_key,state,binding_snapshot,
                 binding_fingerprint,origin_context,accepted,created_at,updated_at)
            SELECT md5('garage-'||g)::uuid,md5('target-'||g)::uuid,'garage','open',g::text,'intent-'||g,
                   'verified','{}','synthetic',jsonb_build_object('kind','automatic_access_garage',
                    'access_event_id',CASE WHEN g<=2 THEN $1::text ELSE md5('event-'||g)::uuid::text END,
                    'target_label','Garage '||g),true,now()+g*interval '1 second',now()
            FROM generate_series(1,$2::integer) g
        """, (str(identity), size))
        await connection.exec_driver_sql("ANALYZE access_device_command_records")

    async def lookup():
        async with AsyncSessionLocal() as session:
            return [(str(r.id), r.label, r.state) for r in await session.execute(automatic_garages(identity))]

    measurements, queries = await measure(lookup)
    assert [r[1] for r in measurements["output"]] == ["Garage 1", "Garage 2"]
    query_plans = await plans(queries)
    if size == 10000:
        for kind in ("actual_plan", "generic_plan"):
            seeks = [n for n in plan_nodes(query_plans[0][kind]) if n.get("Index Name") == "ix_device_command_access_event"]
            assert len(seeks) == 1 and seeks[0]["Actual Rows"] == 2
    write_evidence(tmp_path / f"activity-garages-{size}.json", {
        "dataset": {"commands": size}, "measurements": measurements, "query_plans": query_plans,
    })


async def seed_incidents(size):
    async with engine.begin() as connection:
        await connection.exec_driver_sql("""
            INSERT INTO access_events
              (id,registration_number,direction,decision,confidence,source,occurred_at,timing_classification,raw_payload,created_at,updated_at)
            SELECT md5('access'||g)::uuid, 'SYN'||g,'ENTRY','DENIED',1,'synthetic',
                   '2026-10-01 12:00+00'::timestamptz + g*interval '1 second','UNKNOWN',
                   jsonb_build_object('unused',repeat('x',8192)),now(),now() FROM generate_series(1,$1::integer) g
        """, (size,))
        await connection.exec_driver_sql("""
            INSERT INTO anomalies (id,event_id,anomaly_type,severity,message,created_at,updated_at)
            SELECT md5('incident'||g)::uuid,md5('access'||g)::uuid,'DUPLICATE_ENTRY','WARNING','Test alert',
                   '2026-10-01 12:00+00'::timestamptz + g*interval '1 second',now() FROM generate_series(1,$1::integer) g
        """, (size,))
    # Simulate established history after the bulk insert, including deferred index entries.
    async with engine.connect() as connection:
        await connection.execution_options(isolation_level="AUTOCOMMIT")
        await connection.exec_driver_sql("VACUUM ANALYZE anomalies")
        await connection.exec_driver_sql("VACUUM ANALYZE access_events")


@pytest.mark.parametrize("size", [16, 10000])
async def test_dashboard_incident_workload(isolated_resources, tmp_path, size, monkeypatch):
    from unittest.mock import AsyncMock
    from app.api.v1 import events

    runtime = runtime_config_from_values({key: default for key, (_, default, _) in DEFAULT_DYNAMIC_SETTINGS.items()})
    monkeypatch.setattr(events, "get_runtime_config", AsyncMock(return_value=runtime))
    await seed_incidents(size)

    async def dashboard():
        async with AsyncSessionLocal() as session:
            return await events.list_alerts(User(role=UserRole.STANDARD), session, limit=100)

    measurements, queries = await measure(dashboard)
    assert len(measurements["output"]) == min(size, 100)
    assert measurements["output"][0]["registration_number"] == f"SYN{size}"
    query_plans = await plans(queries)
    assert len(query_plans) == len(queries) == 2
    if size == 10000:
        for kind in ("actual_plan", "generic_plan"):
            scans = [n for n in plan_nodes(query_plans[0][kind]) if n.get("Relation Name") == "anomalies"]
            assert len(scans) == 2
            assert all(n["Actual Rows"] + n.get("Rows Removed by Filter", 0) <= 501 for n in scans)
            for table in ("anomalies", "access_events"):
                selected = [n for n in plan_nodes(query_plans[1][kind]) if n.get("Relation Name") == table]
                assert sum((n["Actual Rows"] + n.get("Rows Removed by Filter", 0)) * n["Actual Loops"]
                           for n in selected) == 100
    assert all("raw_payload" not in sql and "profile_photo_data_url" not in sql for sql, _ in queries)
    write_evidence(tmp_path / f"dashboard-incidents-{size}.json", {
        "dataset": {"alerts": size}, "measurements": measurements, "query_plans": query_plans,
    })


@pytest.mark.parametrize("size", [16, 2000])
async def test_console_workload(isolated_resources, tmp_path, size):
    from app.api.v1.search import global_search
    from app.services.notifications import NotificationService
    from app.services.presence_reads import presence_summary_in_session

    runtime = runtime_config_from_values({key: default for key, (_, default, _) in DEFAULT_DYNAMIC_SETTINGS.items()})
    people = [Person(id=uuid.UUID(int=1000+i), first_name="Resident", last_name=f"{i:04d}",
                     display_name=f"Resident {i:04d}", profile_photo_data_url=BLOB,
                     home_assistant_mobile_app_notify_service=f"notify.mobile_app_synthetic_{i:04d}") for i in range(size)]
    async with AsyncSessionLocal() as session:
        session.add_all(people)
        await session.flush()
        session.add_all(Presence(person_id=p.id, state=PresenceState.EXITED, last_changed_at=NOW) for p in people)
        session.add_all(AccessEvent(id=uuid.UUID(int=i+100000), person_id=p.id,
            registration_number=f"AA{i:04}Z", direction=AccessDirection.EXIT, decision=AccessDecision.GRANTED,
            confidence=1, source="synthetic-live", occurred_at=NOW-timedelta(seconds=i+1),
            raw_payload={"unused": "x"*8192}) for i, p in enumerate(people))
        await session.commit()

    service = NotificationService()
    async def mobile():
        catalog = await service.recipients.home_assistant_mobile_endpoint_catalog(runtime)
        return sorted(catalog, key=lambda item: item["id"])

    async def directory():
        async with AsyncSessionLocal() as session:
            matches = await global_search(User(role=UserRole.STANDARD), session, q="Resident", limit=12)
            return [item.model_dump(exclude_none=True) for item in matches]

    async def dashboard():
        async with AsyncSessionLocal() as session:
            return await presence_summary_in_session(session, timezone=ZoneInfo("Europe/London"), now=NOW)

    for name, lookup in (("recipients", mobile), ("search", directory), ("presence", dashboard)):
        measurements, queries = await measure(lookup)
        result = measurements["output"]
        if name == "recipients":
            assert len(result) == size+1
            assert len(queries) == 1 and "profile_photo_data_url" not in queries[0][0]
        elif name == "search":
            assert [r["label"] for r in result] == [p.display_name for p in people[:12]]
        else:
            assert result["tracked"] == result["counts"]["exited"] == size
            assert result["exited_today"]["hidden"] == size - 6
            assert [p["person_id"] for p in result["exited_today"]["people"]] == [str(p.id) for p in people[:6]]
            assert len(queries) == 1 and "profile_photo_data_url" not in queries[0][0]
        write_evidence(tmp_path / f"console-{name}-{size}.json", {
            "dataset": {"people": size}, "measurements": measurements, "query_plans": await plans(queries),
        })


async def measure_activity_page(tmp_path, size, monkeypatch, name, **filters):
    from unittest.mock import AsyncMock
    from app.api.v1 import events

    runtime = runtime_config_from_values({key: default for key, (_, default, _) in DEFAULT_DYNAMIC_SETTINGS.items()})
    monkeypatch.setattr(events, "get_runtime_config", AsyncMock(return_value=runtime))

    async def visit():
        async with AsyncSessionLocal() as session:
            return (await events.events_history(User(role=UserRole.STANDARD), session, **filters)).items

    measurements, queries = await measure(visit)
    assert len(queries) == 1 and "profile_photo_data_url" not in queries[0][0]
    query_plans = await plans(queries)
    write_evidence(tmp_path / f"activity-{name}-{size}.json", {
        "dataset": {"events": size}, "measurements": measurements, "query_plans": query_plans,
    })
    if size == 10000:
        for kind in ("actual_plan", "generic_plan"):
            nodes = list(plan_nodes(query_plans[0][kind]))
            if filters.get("q"):
                assert {"ix_access_events_activity", "ix_access_events_visitor_name"} <= {
                    node.get("Index Name") for node in nodes}
            for node in nodes:
                if node.get("Relation Name") == "access_events" and node["Actual Loops"]:
                    assert node["Actual Rows"] + node.get("Rows Removed by Filter", 0) < 20
    return measurements["output"]


@pytest.mark.parametrize("size", [16, 10000])
async def test_activity_name_search_workload(isolated_resources, tmp_path, size, monkeypatch):
    await seed_incidents(size)
    async with AsyncSessionLocal() as session:
        person = Person(display_name="Robin Cedar", profile_photo_data_url=BLOB)
        session.add(person)
        await session.flush()
        first, second = (await session.scalars(select(AccessEvent)
            .where(AccessEvent.registration_number.in_(["SYN1", "SYN2"]))
            .order_by(AccessEvent.occurred_at))).all()
        first.person_id = person.id
        second.raw_payload = {"visitor_pass": {"visitor_name": "Guest: Lee Cedar"}}
        await session.commit()
    rows = await measure_activity_page(tmp_path, size, monkeypatch, "names", q="cedar")
    assert [item["registration_number"] for item in rows] == ["SYN2", "SYN1"]


@pytest.mark.parametrize("size", [16, 10000])
async def test_activity_repeat_plate_workload(isolated_resources, tmp_path, size, monkeypatch):
    await seed_incidents(size)
    async with AsyncSessionLocal() as session:
        first, last = (await session.scalars(select(AccessEvent)
            .where(AccessEvent.registration_number.in_(["SYN1", f"SYN{size}"]))
            .order_by(AccessEvent.occurred_at))).all()
        first.raw_payload = {"vehicle_information": {"colour": "WHITE", "make": "PEUGEOT", "model": "PARTNER HDI"}}
        last.registration_number = first.registration_number
        await session.commit()

    rows = await measure_activity_page(tmp_path, size, monkeypatch, "repeat", limit=10)
    assert len(rows) == 10 and rows[0]["vehicle_description"] == "White Peugeot Partner"
    assert all("vehicle_description" not in row for row in rows[1:])


@pytest.mark.parametrize("size", [16, 10000])
async def test_search_history_workload(isolated_resources, tmp_path, size):
    from app.api.v1.search import global_search

    await seed_incidents(size)

    async def visit():
        async with AsyncSessionLocal() as session:
            matches = await global_search(User(role=UserRole.STANDARD), session, q=f"syn {size}", limit=12)
            return [item.model_dump(exclude_none=True) for item in matches]

    measurements, queries = await measure(visit)
    assert [item["type"] for item in measurements["output"]] == ["access_event", "alert"]
    query_plans = await plans(queries)
    assert len(queries) == len(query_plans) == 3
    write_evidence(tmp_path / f"search-visits-{size}.json", {
        "dataset": {"alerts": size, "events": size}, "measurements": measurements, "query_plans": query_plans,
    })
    if size == 10000:
        for kind in ("actual_plan", "generic_plan"):
            data = list(plan_nodes(query_plans[0][kind]))
            assert {"ix_anomalies_search", "ix_access_events_search", "ix_anomalies_event_id"} <= {
                row.get("Index Name") for row in data}
            for row in data:
                if row.get("Relation Name") in {"access_events", "anomalies"} and row["Actual Loops"]:
                    assert row["Actual Rows"] + row.get("Rows Removed by Filter", 0) < 20


@pytest.mark.parametrize("size", [16, 10000])
async def test_activity_detail_workload(isolated_resources, tmp_path, size):
    """Compare one visit with the previous detail projection on the same history."""
    from fastapi.encoders import jsonable_encoder

    from app.services.access.activity import activity_detail
    from app.services.access.event_reads import EVENT_SUMMARY, public_event_payload

    await seed_incidents(size)
    async with engine.connect() as connection:
        visit_id = await connection.scalar(select(AccessEvent.id).where(
            AccessEvent.registration_number == f"SYN{size}"
        ))

    async def visit(role):
        async with AsyncSessionLocal() as session:
            if role == "event":
                row = (await session.execute(EVENT_SUMMARY.where(AccessEvent.id == visit_id))).mappings().one()
                return jsonable_encoder(public_event_payload(row, admin=False))
            return jsonable_encoder(await activity_detail(session, visit_id, admin=role == "admin"))

    expected = None
    evidence = {}
    for role in ("event", "standard", "admin"):
        metrics, queries = await measure(lambda: visit(role))
        response = metrics["output"]
        if role == "event":
            expected = response
        else:
            assert {k: v for k, v in response.items() if k not in ("activity", "evidence")} == expected
            assert response["activity"]["steps"]
            assert ("evidence" in response) == (role == "admin")
        assert "unused" not in json.dumps(response)
        query_plans = await plans(queries)
        assert 0 < len(queries) == len(query_plans) <= 8
        evidence[role] = {"measurements": metrics, "query_plans": query_plans}
    write_evidence(tmp_path / f"activity-detail-{size}.json", {"events": size, "alerts": size, **evidence})
    if size == 10000:
        for row in plan_nodes(evidence):
            if row.get("Relation Name") in {"access_events", "anomalies"} and row["Actual Loops"]:
                assert row["Actual Rows"] + row.get("Rows Removed by Filter", 0) < 20
