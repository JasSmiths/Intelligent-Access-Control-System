"""Durable history and exact alert-group resolution in the isolated validation database."""

import os
import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from sqlalchemy import select

assert {path.name for path in Path('/sys/class/net').iterdir()} == {'lo'}
assert '@127.0.0.1:5432/iacs_validation_' in os.environ.get('IACS_DATABASE_URL', '')

from app.api.dependencies import admin_user
from app.api.v1 import access, action_confirmations, events
from test_support.users import synthetic_user
from app.api.v1.events import AlertActionRequest, AlertGroupConfirmationRequest
from app.db.session import AsyncSessionLocal, engine
from app.models import AccessEvent, Anomaly, AuditLog, MovementSagaRecord
from app.models.enums import (AccessDecision, AccessDirection, AnomalySeverity, AnomalyType,
                             MovementSagaState, TimingClassification, UserRole)
from app.services import action_confirmations as confirmation_owner

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(autouse=True)
async def _isolated_owner(monkeypatch):
    monkeypatch.setattr(events, 'get_runtime_config', _site_config)
    yield
    await engine.dispose()


async def _site_config():
    return SimpleNamespace(site_timezone='Europe/London')


async def _alert(plate: str, stamp: datetime) -> Anomaly:
    row = Anomaly(anomaly_type=AnomalyType.UNAUTHORIZED_PLATE, severity=AnomalySeverity.CRITICAL,
                  message='Synthetic denied plate', context={'registration_number': plate}, created_at=stamp)
    async with AsyncSessionLocal() as session:
        session.add(row)
        await session.commit()
    return row


async def _page(actor, cursor=None, *, limit=50, q=None):
    async with AsyncSessionLocal() as session:
        return await events.alerts_history(
            status_filter='open', severity=None, type_filter=None, q=q,
            from_=None, to=None, limit=limit, cursor=cursor, _=actor, session=session,
        )


async def test_group_over_200_freezes_exact_members_and_later_arrivals() -> None:
    actor = await synthetic_user()
    plate = 'H' + uuid4().hex[:9].upper()
    now = datetime.now(UTC)
    stamp = now - timedelta(seconds=15)
    async with AsyncSessionLocal() as session:
        session.add_all([
            Anomaly(anomaly_type=AnomalyType.UNAUTHORIZED_PLATE, severity=AnomalySeverity.CRITICAL,
                    message='Synthetic denied plate', context={'registration_number': plate}, created_at=stamp)
            for _ in range(230)
        ])
        await session.commit()
    page = await _page(actor, q=plate)
    assert len(page.items) == 1
    group = page.items[0]
    assert group['count'] == 230 and group['severity'] == 'warning'
    async with AsyncSessionLocal() as session:
        prepared = await events.confirm_alert_group(
            AlertGroupConfirmationRequest(group_id=group['id'], as_of=page.as_of,
                                          member_hash=group['member_hash'], count=230, note='Reviewed'),
            actor, session,
        )
    late = await _alert(plate, datetime.now(UTC))
    async with AsyncSessionLocal() as session:
        result = await events.action_alerts(
            AlertActionRequest(group_id=group['id'], confirmation_token=prepared['confirmation_token'],
                               action='resolve', note='Reviewed'), actor, session,
        )
    assert result['updated'] == 230
    async with AsyncSessionLocal() as session:
        assert (await session.get(Anomaly, late.id)).resolved_at is None
        assert len((await session.scalars(select(Anomaly).where(Anomaly.id.in_(result['alert_ids'])))).all()) == 230
        assert await session.scalar(select(AuditLog).where(AuditLog.action == 'alert.resolve',
                                                         AuditLog.actor_user_id == actor.id)) is not None
        with pytest.raises(HTTPException) as replay:
            await events.action_alerts(
                AlertActionRequest(group_id=group['id'], confirmation_token=prepared['confirmation_token'],
                                   action='resolve', note='Reviewed'), actor, session,
            )
        assert replay.value.status_code == 409


async def test_group_prepare_rejects_changed_membership_and_generic_forgery() -> None:
    actor = await synthetic_user()
    plate = 'H' + uuid4().hex[:9].upper()
    await _alert(plate, datetime.now(UTC) - timedelta(seconds=5))
    page = await _page(actor, q=plate)
    group = page.items[0]
    await _alert(plate, page.as_of - timedelta(microseconds=1))
    async with AsyncSessionLocal() as session:
        with pytest.raises(HTTPException) as stale:
            await events.confirm_alert_group(
                AlertGroupConfirmationRequest(group_id=group['id'], as_of=page.as_of,
                                              member_hash=group['member_hash'], count=1), actor, session,
            )
        assert stale.value.status_code == 409
    app = FastAPI()
    app.include_router(action_confirmations.router, prefix='/api/v1/action-confirmations')
    app.dependency_overrides[admin_user] = lambda: actor
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://synthetic') as client:
        response = await client.post('/api/v1/action-confirmations', json={
            'action': ' alert.group.resolve ', 'payload': {'group_id': group['id'], 'action': 'resolve'},
            'metadata': {'alert_ids': [group['representative_id']]},
        })
    assert response.status_code == 403


async def test_group_audit_failure_rolls_back_all_members_and_confirmation(monkeypatch) -> None:
    actor = await synthetic_user()
    plate = 'H' + uuid4().hex[:9].upper()
    await _alert(plate, datetime.now(UTC) - timedelta(seconds=5))
    page = await _page(actor, q=plate)
    group = page.items[0]
    async with AsyncSessionLocal() as session:
        prepared = await events.confirm_alert_group(
            AlertGroupConfirmationRequest(group_id=group['id'], as_of=page.as_of,
                                          member_hash=group['member_hash'], count=1), actor, session,
        )

    async def fail_audit(*_args, **_kwargs):
        raise RuntimeError('synthetic audit failure')

    monkeypatch.setattr(events, 'write_audit_log', fail_audit)
    async with AsyncSessionLocal() as session:
        with pytest.raises(RuntimeError, match='synthetic audit failure'):
            await events.action_alerts(
                AlertActionRequest(group_id=group['id'], confirmation_token=prepared['confirmation_token'],
                                   action='resolve'), actor, session,
            )
        await session.rollback()
    async with AsyncSessionLocal() as session:
        assert (await session.get(Anomaly, group['representative_id'])).resolved_at is None
        confirmation = await confirmation_owner.find_action_confirmation(
            session, confirmation_owner.confirmation_token_hash(prepared['confirmation_token']))
        assert confirmation is not None and confirmation.consumed_at is None


async def test_event_and_movement_history_keyset_ties_and_new_arrival_cutoff() -> None:
    actor = await synthetic_user()
    plate = 'H' + uuid4().hex[:9].upper()
    stamp = datetime.now(UTC) - timedelta(days=1)
    event_ids = []
    movement_ids = []
    async with AsyncSessionLocal() as session:
        for index in range(260):
            event = AccessEvent(registration_number=plate, direction=AccessDirection.ENTRY,
                                decision=AccessDecision.GRANTED, confidence=.9, source='synthetic-history',
                                occurred_at=stamp, timing_classification=TimingClassification.NORMAL,
                                created_at=stamp)
            movement = MovementSagaRecord(idempotency_key=f'synthetic-history-{uuid4().hex}',
                                          registration_number=plate, source='synthetic-history',
                                          state=MovementSagaState.COMPLETED, occurred_at=stamp,
                                          gate_command_required=False, presence_committed=True,
                                          reconciliation_required=False, created_at=stamp)
            session.add_all([event, movement])
            event_ids.append(event)
            movement_ids.append(movement)
        await session.commit()
    expected_events = {str(row.id) for row in event_ids}
    expected_movements = {str(row.id) for row in movement_ids}

    async def fetch_events(cursor):
        async with AsyncSessionLocal() as session:
            return await events.events_history(limit=50, cursor=cursor, q=plate, from_=None, to=None,
                                                direction=None, decision=None, _=actor, session=session)

    async def fetch_movements(cursor):
        async with AsyncSessionLocal() as session:
            return await access.movements_history(_=actor, session=session, limit=50, cursor=cursor,
                                                  q=plate, from_=None, to=None, state=None,
                                                  reconciliation_required=None, category=None)

    first_events = await fetch_events(None)
    first_movements = await fetch_movements(None)
    async with AsyncSessionLocal() as session:
        session.add_all([
            AccessEvent(registration_number=plate, direction=AccessDirection.ENTRY,
                        decision=AccessDecision.GRANTED, confidence=.9, source='synthetic-history',
                        occurred_at=stamp, timing_classification=TimingClassification.NORMAL),
            MovementSagaRecord(idempotency_key=f'synthetic-history-{uuid4().hex}',
                               registration_number=plate, source='synthetic-history',
                               state=MovementSagaState.COMPLETED, occurred_at=stamp,
                               gate_command_required=False, presence_committed=True,
                               reconciliation_required=False),
        ])
        await session.commit()
    for first, fetch, expected in ((first_events, fetch_events, expected_events),
                                   (first_movements, fetch_movements, expected_movements)):
        seen = [item['id'] for item in first.items]
        page = first
        while page.next_cursor:
            page = await fetch(page.next_cursor)
            seen.extend(item['id'] for item in page.items)
        assert len(seen) == 260 and len(set(seen)) == 260
        assert set(seen) == expected
        assert await fetch(first.cursor) == first
        assert seen == sorted(seen, reverse=True)  # every occurrence has the same timestamp


async def test_alert_history_display_severity_and_older_member_search() -> None:
    actor = await synthetic_user()
    plate = 'H' + uuid4().hex[:9].upper()
    old = datetime.now(UTC) - timedelta(minutes=2)
    async with AsyncSessionLocal() as session:
        session.add_all([
            Anomaly(anomaly_type=AnomalyType.UNAUTHORIZED_PLATE, severity=AnomalySeverity.CRITICAL,
                    message='Unique needle in oldest member', context={'registration_number': plate}, created_at=old),
            Anomaly(anomaly_type=AnomalyType.UNAUTHORIZED_PLATE, severity=AnomalySeverity.CRITICAL,
                    message='Recent member', context={'registration_number': plate}, created_at=old + timedelta(seconds=30)),
            Anomaly(anomaly_type=AnomalyType.DUPLICATE_ENTRY, severity=AnomalySeverity.CRITICAL,
                    message='Standalone severe alert', context={'registration_number': plate}, created_at=old),
        ])
        await session.commit()
    async with AsyncSessionLocal() as session:
        warning = await events.alerts_history(status_filter='open', severity=AnomalySeverity.WARNING,
            type_filter=None, q='Unique needle', from_=None, to=None, limit=50, cursor=None, _=actor, session=session)
        assert len(warning.items) == 1 and warning.items[0]['count'] == 2
        assert warning.items[0]['severity'] == 'warning'
        critical = await events.alerts_history(status_filter='open', severity=AnomalySeverity.CRITICAL,
            type_filter=None, q='Standalone severe', from_=None, to=None, limit=50, cursor=None, _=actor, session=session)
        assert len(critical.items) == 1 and critical.items[0]['severity'] == 'critical'
        displayed = await events.alerts_history(status_filter='open', severity=AnomalySeverity.WARNING,
            type_filter=None, q='Unauthorised Plate, Access Denied', from_=None, to=None,
            limit=250, cursor=None, _=actor, session=session)
        assert any(item['registration_number'] == plate for item in displayed.items)


async def test_public_alert_results_distinguish_external_admission_and_do_not_search_hidden_context():
    actor = await synthetic_user(UserRole.STANDARD)
    plate = "EX" + uuid4().hex[:9].upper()
    tag = uuid4().hex
    stamp = (datetime.now(UTC) - timedelta(days=1)).replace(hour=10)
    external = Anomaly(anomaly_type=AnomalyType.UNAUTHORIZED_PLATE, severity=AnomalySeverity.WARNING,
                       message="Unauthorised Plate, Admitted Externally", created_at=stamp,
                       context={"registration_number": plate, "external_admission": {"mode": "arrival", "detail": tag}})
    async with AsyncSessionLocal() as session:
        session.add(external)
        await session.commit()
        assert not (await _page(actor, q=tag)).items
        assert not await events.list_alerts(actor, session, q=tag)
        [only] = (await _page(actor, q=plate)).items
        assert only["message"] == external.message
        await _alert(plate, stamp + timedelta(seconds=30))
        combined = await events.alert_detail(external.id, actor, session)
        assert combined["count"] == 2
        assert "Denied" in combined["message"] and "Admitted Externally" in combined["message"]


async def test_group_target_actor_expiry_and_concurrent_single_use() -> None:
    actor = await synthetic_user()
    other = await synthetic_user()
    plate = 'H' + uuid4().hex[:9].upper()
    await _alert(plate, datetime.now(UTC) - timedelta(seconds=5))
    page = await _page(actor, q=plate)
    group = page.items[0]
    async with AsyncSessionLocal() as session:
        prepared = await events.confirm_alert_group(
            AlertGroupConfirmationRequest(group_id=group['id'], as_of=page.as_of,
                                          member_hash=group['member_hash'], count=1), actor, session,
        )
    request = AlertActionRequest(group_id=group['id'], confirmation_token=prepared['confirmation_token'], action='resolve')
    async with AsyncSessionLocal() as session:
        with pytest.raises(HTTPException) as wrong_actor:
            await events.action_alerts(request, other, session)
        assert wrong_actor.value.status_code == 403

    async def resolve_once():
        async with AsyncSessionLocal() as session:
            try:
                return (await events.action_alerts(request, actor, session))['updated']
            except HTTPException as exc:
                return exc.status_code

    results = await asyncio.gather(resolve_once(), resolve_once())
    assert sorted(results) == [1, 409]

    expired_plate = 'H' + uuid4().hex[:9].upper()
    await _alert(expired_plate, datetime.now(UTC) - timedelta(seconds=5))
    expired_page = await _page(actor, q=expired_plate)
    expired_group = expired_page.items[0]
    async with AsyncSessionLocal() as session:
        expired = await events.confirm_alert_group(
            AlertGroupConfirmationRequest(group_id=expired_group['id'], as_of=expired_page.as_of,
                                          member_hash=expired_group['member_hash'], count=1), actor, session,
        )
    async with AsyncSessionLocal() as session:
        confirmation = await confirmation_owner.find_action_confirmation(
            session, confirmation_owner.confirmation_token_hash(expired['confirmation_token']))
        confirmation.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    async with AsyncSessionLocal() as session:
        with pytest.raises(HTTPException) as stale:
            await events.action_alerts(
                AlertActionRequest(group_id=expired_group['id'], confirmation_token=expired['confirmation_token'],
                                   action='resolve'), actor, session,
            )
        assert stale.value.status_code == 403
        assert (await session.get(Anomaly, expired_group['representative_id'])).resolved_at is None


async def test_blank_plate_group_is_resolvable() -> None:
    actor = await synthetic_user(UserRole.STANDARD)
    row = Anomaly(anomaly_type=AnomalyType.UNAUTHORIZED_PLATE, severity=AnomalySeverity.WARNING,
                  message='Synthetic legacy missing plate', context={}, created_at=datetime.now(UTC) - timedelta(seconds=5))
    async with AsyncSessionLocal() as session:
        session.add(row)
        await session.commit()
    async with AsyncSessionLocal() as session:
        page = await events.alerts_history(status_filter='open', severity=None,
            type_filter=AnomalyType.UNAUTHORIZED_PLATE, q='Synthetic legacy missing plate',
            from_=None, to=None, limit=50, cursor=None, _=actor, session=session)
        group = page.items[0]
        assert group['registration_number'] == ''
        prepared = await events.confirm_alert_group(
            AlertGroupConfirmationRequest(group_id=group['id'], as_of=page.as_of,
                                          member_hash=group['member_hash'], count=1), actor, session,
        )
    async with AsyncSessionLocal() as session:
        result = await events.action_alerts(
            AlertActionRequest(group_id=group['id'], confirmation_token=prepared['confirmation_token'],
                               action='resolve'), actor, session,
        )
        assert result['updated'] == 1


async def test_alert_history_pages_over_250_logical_groups_with_timestamp_ties() -> None:
    actor = await synthetic_user()
    marker = 'H' + uuid4().hex[:6].upper()
    stamp = datetime.now(UTC) - timedelta(days=1)
    async with AsyncSessionLocal() as session:
        session.add_all([
            Anomaly(anomaly_type=AnomalyType.UNAUTHORIZED_PLATE, severity=AnomalySeverity.WARNING,
                    message='Synthetic group history', context={'registration_number': f'{marker}{index:03d}'},
                    created_at=stamp)
            for index in range(260)
        ])
        await session.commit()
    seen = []
    cursor = None
    while True:
        page = await _page(actor, cursor=cursor, limit=50, q=marker)
        seen.extend(item['id'] for item in page.items)
        if not page.next_cursor:
            break
        cursor = page.next_cursor
    assert len(seen) == len(set(seen)) == 260


async def test_local_date_range_is_inclusive_start_exclusive_end_across_dst() -> None:
    actor = await synthetic_user()
    plate = 'H' + uuid4().hex[:9].upper()
    # Europe/London spring day is 23 hours: 00:00 UTC inclusive to 23:00 UTC exclusive.
    await _alert(plate, datetime(2026, 3, 29, 0, 0, tzinfo=UTC))
    await _alert(plate, datetime(2026, 3, 29, 22, 59, tzinfo=UTC))
    await _alert(plate, datetime(2026, 3, 29, 23, 0, tzinfo=UTC))
    async with AsyncSessionLocal() as session:
        page = await events.alerts_history(status_filter='open', severity=None, type_filter=None,
            q=plate, from_='2026-03-29', to='2026-03-30', limit=50, cursor=None, _=actor, session=session)
        assert len(page.items) == 1 and page.items[0]['count'] == 2
        next_day = await events.alerts_history(status_filter='open', severity=None, type_filter=None,
            q=plate, from_='2026-03-30', to='2026-03-31', limit=50, cursor=None, _=actor, session=session)
        assert len(next_day.items) == 1 and next_day.items[0]['count'] == 1


async def test_dashboard_prioritises_older_unresolved_incidents_and_only_admin_can_resolve():
    standard, admin = await synthetic_user(UserRole.STANDARD), await synthetic_user()
    tag = uuid4().hex
    stamp = datetime.now(UTC) - timedelta(days=1)
    async with AsyncSessionLocal() as session:
        incident = Anomaly(anomaly_type=AnomalyType.OPERATIONAL, severity=AnomalySeverity.CRITICAL,
                           message=f"Gate rejected the request {tag}", created_at=stamp)
        session.add(incident)
        session.add_all(Anomaly(anomaly_type=AnomalyType.UNAUTHORIZED_PLATE, severity=AnomalySeverity.WARNING,
            message=f"Denied {tag}", context={"registration_number": f"SYN{i}"}, created_at=stamp + timedelta(seconds=i))
            for i in range(1, 100))
        await session.commit()
        dashboard = await events.list_alerts(standard, session, q=tag, limit=3)
        assert len(dashboard) == 3 and dashboard[0]["id"] == str(incident.id)
        request = AlertActionRequest(alert_ids=[incident.id], action="resolve", note="Reviewed")
        with pytest.raises(HTTPException) as error:
            await events.action_alerts(request, standard, session)
        assert error.value.status_code == 403
        await events.action_alerts(request, admin, session)
        assert not await events.list_alerts(standard, session, q=tag, type_filter=AnomalyType.OPERATIONAL)
    async with AsyncSessionLocal() as session:
        result = await events.list_alerts(standard, session, q=tag, status_filter="resolved")
        assert result[0]["resolved_by"]["id"] == str(admin.id)


@pytest.mark.parametrize("size", [16, 2000])
async def test_busy_day_history_read_cost(tmp_path, size):
    """Record actual grouped and compact reads, excluding seeding and plan capture."""
    import json
    import time
    import tracemalloc
    from uuid import NAMESPACE_URL, uuid5

    from sqlalchemy import event, insert

    from scripts.benchmarks.evidence import plan_nodes, write_evidence

    actor = await synthetic_user()
    plate = f"DAY{size}"
    stamp = datetime(2025, 7, 1, 12, tzinfo=UTC)
    async with AsyncSessionLocal() as session:
        await session.execute(insert(AccessEvent), [
            dict(id=uuid5(NAMESPACE_URL, f"{plate}/event/{i}"), registration_number=plate,
                 direction=AccessDirection.DENIED, decision=AccessDecision.DENIED, confidence=.9,
                 source="fixture", occurred_at=stamp, created_at=stamp,
                 timing_classification=TimingClassification.NORMAL)
            for i in range(size)
        ])
        await session.execute(insert(Anomaly), [
            dict(id=uuid5(NAMESPACE_URL, f"{plate}/alert/{i}"), created_at=stamp,
                 event_id=uuid5(NAMESPACE_URL, f"{plate}/event/{i}"),
                 anomaly_type=AnomalyType.UNAUTHORIZED_PLATE, severity=AnomalySeverity.WARNING,
                 message="Synthetic denied plate")
            for i in range(size)
        ])

        async def read_alerts():
            return await events.alerts_history(status_filter="open", severity=None, type_filter=None,
                q=plate, from_=None, to=None, limit=50, cursor=None, _=actor, session=session)

        async def read_visits():
            return await events.events_history(limit=50, cursor=None, q=plate, from_=None, to=None,
                direction=None, decision=None, _=actor, session=session)

        captured = []

        def record(_connection, _cursor, sql, params, _context, _many):
            captured.append((sql, params))

        for name, read in (("alerts", read_alerts), ("visits", read_visits)):
            expected = (await read()).items
            if name == "alerts":
                assert len(expected) == 1 and expected[0]["count"] == size
                assert "alert_ids" not in expected[0]
                members = [uuid5(NAMESPACE_URL, f"{plate}/alert/{i}") for i in range(size)]
                assert expected[0]["member_hash"] == events._alert_member_hash(members)
                assert expected[0]["representative_id"] == str(max(members))
                assert await events.list_alerts(actor, session, q=plate, limit=1) == expected
            else:
                assert len(expected) == min(50, size)
                assert all(row["anomaly_count"] == row["open_anomaly_count"] == 1
                           and row["outcome"] == "denied" for row in expected)
            samples = []
            event.listen(engine.sync_engine, "before_cursor_execute", record)
            try:
                for _ in range(3):
                    captured.clear()
                    tracemalloc.start()
                    try:
                        start = time.perf_counter()
                        rows = (await read()).items
                        samples.append(dict(seconds=time.perf_counter() - start, queries=len(captured),
                                            peak_bytes=tracemalloc.get_traced_memory()[1]))
                    finally:
                        tracemalloc.stop()
                    assert rows == expected
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", record)
            conn = await session.connection()
            plans = []
            for sql, params in captured:
                assert sql.lstrip().upper().startswith(("SELECT", "WITH"))
                plan = await conn.run_sync(lambda sync, sql=sql, params=params: sync.exec_driver_sql(
                    "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params).scalar_one())
                plans.append(json.loads(plan) if isinstance(plan, str) else plan)
            payload_bytes = len(json.dumps(expected, separators=(",", ":")).encode())
            assert len(plans) == (2 if name == "alerts" else 1)
            if name == "alerts":
                assert payload_bytes < 1024
            elif size == 2000:
                # Only the page and its lookahead should need alert counts.
                counts = [node for node in plan_nodes(plans) if node.get("Relation Name") == "anomalies"]
                assert sum(node["Actual Rows"] * node["Actual Loops"] for node in counts) == 51
            write_evidence(tmp_path / f"busy-{name}-{size}.json", {
                "size": size, "samples": samples, "plans": plans, "items": expected,
                "payload_bytes": payload_bytes,
            })
        await session.rollback()


@pytest.mark.parametrize("decision,direction,state,admission,proof,review,outcome", [
    ("denied", "denied", "completed", "denied", None, False, "denied"),
    ("granted", "entry", "completed", "verified", {"proof": True}, False, "confirmed"),
    ("granted", "entry", "reconciliation_required", "verified", {"proof": True}, True, "confirmed"),
    ("granted", "entry", "completed", "verified", {}, False, "unknown"),
    ("granted", "entry", "completed", None, None, False, "unknown"),
    ("granted", "entry", "failed", "denied", None, False, "failed"),
    ("granted", "entry", "physical_command_accepted", "pending", None, False, "pending"),
    ("granted", "exit", "completed", "not_required", None, False, "departure"),
    ("granted", "entry", "completed", "historical", {"mode": "historical"}, False, "historical"),
])
async def test_history_detail_and_movement_filters_agree(monkeypatch, decision, direction, state, admission, proof, review, outcome):
    from app.services.access.activity import activity_detail

    monkeypatch.setattr(access, "get_runtime_config", _site_config)
    actor = await synthetic_user()
    plate, stamp = "SYNC" + uuid4().hex[:7].upper(), datetime.now(UTC) - timedelta(minutes=5)
    async with AsyncSessionLocal() as session:
        visit = AccessEvent(id=uuid4(), registration_number=plate, decision=AccessDecision(decision), direction=AccessDirection(direction),
                            occurred_at=stamp, confidence=1, source="fixture", timing_classification=TimingClassification.NORMAL)
        movement = MovementSagaRecord(idempotency_key=plate, registration_number=plate, source="fixture",
            state=MovementSagaState(state), occurred_at=stamp, access_event=visit, decision=visit.decision,
            direction=visit.direction, admission_status=admission, admission_evidence=proof, reconciliation_required=review)
        issue = Anomaly(event=visit, severity=AnomalySeverity.WARNING,
                        anomaly_type=AnomalyType.OPERATIONAL, message="Check this visit")
        session.add_all([visit, movement, issue])
        await session.flush()
        async def movements(category):
            return (await access.movements_history(_=actor, session=session, limit=10, cursor=None,
                q=plate, from_=None, to=None, state=None, reconciliation_required=None, category=category)).items

        assert (await movements(outcome))[0]["outcome"] == outcome
        assert bool(await movements("confirmed")) == (outcome == "confirmed")
        assert bool(await movements("needs_reconciliation")) == review
        assert (await access.movement_detail(movement.id, actor, session))["outcome"] == outcome
        for resolved in (False, True):
            if resolved:
                issue.resolved_at = datetime.now(UTC)
                await session.flush()
            history = await events.events_history(limit=10, cursor=None, q=plate, from_=None, to=None,
                                                   direction=None, decision=None, _=actor, session=session)
            item, = history.items
            assert item["outcome"] == outcome and item["anomaly_count"] == 1
            assert item["open_anomaly_count"] == int(not resolved)
            family = await activity_detail(session, visit.id, admin=False)
            assert family["outcome"] == outcome and family["movement_saga"] is None
            alert, = [step for step in family["activity"].steps if step.kind == "alert"]
            assert alert.tone == ("information" if resolved else "pending")
            assert alert.text == ("1 alert was resolved." if resolved else "1 open alert needs attention.")
        await session.rollback()

async def test_notification_review_preserves_receipts_keeps_legacy_in_history_and_hides_private_notes():
    from app.api.v1.notifications import get_notification_run, list_notification_runs
    from app.models import NotificationRun
    from app.services.attention import Problem, report_problem

    standard, admin = await synthetic_user(UserRole.STANDARD), await synthetic_user()
    now = datetime.now(UTC)
    group = [uuid4() for _ in range(77)]
    async with AsyncSessionLocal() as session:
        for index, identity in enumerate(group):
            session.add(NotificationRun(
                id=identity, trigger_event="authorized_entry", subject="Synthetic", severity="info",
                status="review_required" if index < 56 else "provider_accepted",
                recovery_version=None if index < 54 else 1,
                queued_at=now + timedelta(seconds=index), context={"private": "never display"},
                delivery_plan=[], review_reason="provider_outcome_unknown" if index < 56 else None,
            ))
        for identity in group[54:56]:
            assert await report_problem(session, Problem.NOTIFICATION, identity, "A notification needs review.")
        await session.commit()
        assert all(item["status"] == "provider_accepted" for item in await list_notification_runs(admin, session, limit=20))
        uncertain = []
        for offset in (0, 20, 40):
            uncertain.extend(await list_notification_runs(admin, session, review_only=True, limit=20, offset=offset))
        assert [row["id"] for row in uncertain] == [str(identity) for identity in reversed(group[:56])]
        assert [row["review_state"] for row in uncertain] == ["open"] * 2 + [None] * 54
        identity = group[55]
        incident = Problem.NOTIFICATION.identity(identity)
        assert "notification_run_id" not in await events.alert_detail(incident, standard, session)
        detail = await events.alert_detail(incident, admin, session)
        assert detail["notification_run_id"] == str(identity)
        assert (await _page(admin, q="notification needs review")).items[0]["notification_run_id"] in {str(key) for key in group[54:56]}
        before = await get_notification_run(identity, admin, session)
        assert "private" not in str(before)
        note = "Admin-only review"
        await events.action_alerts(AlertActionRequest(alert_ids=[incident], action="resolve", note=note), admin, session)
        assert (await events.alert_detail(incident, standard, session))["resolution_note"] is None
        assert (await events.alert_detail(incident, admin, session))["resolution_note"] == note
        assert all(item["resolution_note"] is None and "notification_run_id" not in item
                   for item in await events.list_alerts(standard, session, status_filter="resolved", q="notification needs review"))
        assert await get_notification_run(identity, admin, session) == {**before, "review_state": "reviewed"}
        await events.action_alerts(AlertActionRequest(alert_ids=[incident], action="reopen"), admin, session)
        assert await get_notification_run(identity, admin, session) == before
        assert len((await session.scalars(select(NotificationRun.id))).all()) == len(group)

async def test_group_detail_dashboard_and_history_keep_latest_available_image(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.snapshots.settings.data_dir", tmp_path)
    actor = await synthetic_user()
    plate = "IMG" + uuid4().hex[:6].upper()
    stamp = datetime(2026, 4, 27, 21, 58, tzinfo=UTC)
    async with AsyncSessionLocal() as session:
        members = []
        for minutes in (0, 1, 2, 63):  # The last one is on the next UK calendar day.
            alert_id, seen = uuid4(), stamp + timedelta(minutes=minutes)
            snapshot = dict(url=f"/api/v1/alerts/{alert_id}/snapshot", bytes=4096, captured_at=seen.isoformat())
            members.append(Anomaly(id=alert_id, created_at=seen, anomaly_type=AnomalyType.UNAUTHORIZED_PLATE,
                severity=AnomalySeverity.CRITICAL, message="Synthetic unknown",
                context=dict(registration_number=plate, snapshot=snapshot)))
        session.add_all(members)
        await session.flush()
        for member in members[:2]:
            path = tmp_path / "alert-snapshots" / f"{member.id}.jpg"
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"jpeg")
        page = await events.alerts_history(actor, session, q=plate)
        latest, group = page.items
        assert latest["local_date"] == "2026-04-28" and latest["snapshot_url"] is None
        assert group["local_date"] == "2026-04-27" and group["count"] == 3
        assert group["first_seen_at"] == stamp.isoformat()
        assert group["last_seen_at"] == members[2].created_at.isoformat()
        assert group["representative_id"] == str(members[2].id)
        assert group["snapshot_url"] == members[1].context["snapshot"]["url"] and group["snapshot_bytes"] == 4096
        assert group["member_hash"] == events._alert_member_hash([row.id for row in members[:3]])
        assert group["severity"] == "warning" and group["message"] == "Unauthorised Plate, Access Denied"
        assert await events.list_alerts(actor, session, q=plate) == page.items
        detail = await events.alert_detail(members[0].id, actor, session)
        assert detail.pop("as_of") and detail == group


async def test_activity_names_follow_event_links_and_search_across_pages():
    from app.models import Person, Vehicle

    family, admin = await synthetic_user(UserRole.STANDARD), await synthetic_user()
    stamp = datetime.now(UTC) - timedelta(minutes=3)
    async with AsyncSessionLocal() as session:
        original = Person(display_name="Casey North", profile_photo_data_url="private-photo")
        current = Person(display_name="New owner")
        vehicle = Vehicle(registration_number="EV12 OLD", owner=current)
        session.add_all([vehicle, original])
        await session.flush()

        def visit(plate, **fields):
            return AccessEvent(id=uuid4(), occurred_at=stamp, registration_number=plate,
                direction=AccessDirection.ENTRY, decision=AccessDecision.GRANTED, confidence=1,
                source="fixture", **fields)

        # One row matches both registration and person. An unrelated newer
        # observation must not use up the page before name filtering.
        info = {"colour": "BLUE", "make": "FORD", "model": "TRANSIT CUSTOM"}
        resident = visit("NORTH1", person_id=original.id, raw_payload={"vehicle_information": info})
        linked = visit(vehicle.registration_number, vehicle_id=vehicle.id, person_id=original.id)
        visitor = visit("GUEST1", raw_payload={"visitor_pass": {"visitor_name": "Rowan North%_",
            "visitor_phone": "private-phone"}, "vehicle_information": info})
        unrelated = visit("OTHER", raw_payload={"visitor_pass": {"visitor_name": {"private": "North"}}})
        unrelated.occurred_at += timedelta(seconds=5)
        session.add_all([resident, linked, visitor, unrelated])
        await session.flush()
        for actor in (family, admin):
            first = await events.events_history(actor, session, q="noRTh", limit=2)
            assert first.next_cursor and len(first.items) == 2
            last = await events.events_history(actor, session, q="noRTh", limit=2, cursor=first.next_cursor)
            rows = first.items + last.items
            assert not last.next_cursor
            assert [item["id"] for item in rows] == sorted(map(str, [resident.id, linked.id, visitor.id]), reverse=True)
            assert len([item for item in rows if item["person_name"] == "Casey North"]) == 2
            assert all("vehicle_description" not in item for item in rows)
            assert "private" not in str(rows)
            guest, = (await events.events_history(actor, session, q="North%_")).items
            assert guest["person_name"] is None and guest["visitor_name"] == "Rowan North%_"
            assert not (await events.events_history(actor, session, q="North", direction=AccessDirection.EXIT)).items
            for term in ("New owner", "private-phone", "private-photo"):
                assert not (await events.events_history(actor, session, q=term)).items


async def test_activity_prefers_the_unregistered_vehicles_own_saved_details():
    from app.models import Vehicle

    async with AsyncSessionLocal() as session:
        registered = Vehicle(registration_number="DEMO1")
        session.add(registered)
        await session.flush()

        def visit(plate, info, **fields):
            return AccessEvent(id=uuid4(), occurred_at=datetime.now(UTC), registration_number=plate,
                direction=AccessDirection.DENIED, decision=AccessDecision.DENIED, confidence=1,
                source="fixture", raw_payload={"vehicle_information": info}, **fields)

        # The same plate was unregistered at the first visit, then linked later.
        bmw = {"colour": " BLUE ", "make": "BMW", "model": "3 SERIES 320D M SPORT",
               "providers": {"private": "provider evidence"}}
        earlier = visit("DEMO1", bmw)
        linked = visit("DEMO1", bmw, vehicle_id=registered.id)
        partial = visit("DEMO2", {"colour": "red", "make": "FORD"})
        malformed = visit("DEMO3", {"colour": " ", "make": ["private"], "model": {"private": 1}})
        session.add_all([earlier, linked, partial, malformed])
        await session.flush()

        for actor in (await synthetic_user(UserRole.STANDARD), await synthetic_user()):
            page = await events.events_history(actor, session, q="DEMO")
            rows = {item["id"]: item for item in page.items}
            assert rows[str(earlier.id)]["vehicle_description"] == "Blue BMW 3 Series"
            assert rows[str(partial.id)]["vehicle_description"] == "Red Ford"
            assert "vehicle_description" not in rows[str(linked.id)]
            assert "vehicle_description" not in rows[str(malformed.id)]
            assert "private" not in str(rows)


async def test_activity_reuses_only_an_earlier_unnamed_exact_plate_on_the_same_site_day():
    # London midnight is 23:00 UTC in July. Exercise both sides of it and a
    # second sighting after UTC midnight, outside the first sighting's page.
    midnight = datetime(2026, 7, 1, 23, tzinfo=UTC)
    details = {"colour": "WHITE", "make": "PEUGEOT", "model": "PARTNER BLUEHDI PROFESSIONAL"}

    def visit(minutes, info=None, *, plate="AX14VAN", visitor=None, **fields):
        payload = {}
        if info is not None:
            payload["vehicle_information"] = info
        if visitor:
            payload["visitor_pass"] = {"visitor_name": visitor}
        return AccessEvent(id=uuid4(), occurred_at=midnight + timedelta(minutes=minutes),
            registration_number=plate, decision=AccessDecision.DENIED, direction=AccessDirection.DENIED,
            confidence=1, source="fixture", raw_payload=payload, **fields)

    async with AsyncSessionLocal() as session:
        first = visit(1)
        repeat = visit(100)
        partial = visit(110, {"colour": "Red"})
        session.add_all([
            visit(-1, details), first, visit(5, {"make": "Ford"}), visit(10, details),
            visit(30, {"colour": "Blue"}, plate="AX14VAM"),
            visit(40, {"colour": "Black"}, visitor="Named Guest"),
            visit(50, {"make": [], "model": " "}),
            visit(60, {"make": "Late"}, created_at=datetime.now(UTC) + timedelta(hours=1)),
            repeat, partial,
        ])
        await session.flush()
        for actor in (await synthetic_user(UserRole.STANDARD), await synthetic_user()):
            page = await events.events_history(actor, session, q="AX14VAN", limit=1)
            assert page.items[0]["vehicle_description"] == "Red"
            second = await events.events_history(actor, session, q="AX14VAN", limit=1, cursor=page.next_cursor)
            assert second.items[0]["id"] == str(repeat.id)
            assert second.items[0]["vehicle_description"] == "White Peugeot Partner"
            visible = await events.events_history(actor, session, q="AX14VAN", from_="2026-07-02T00:00Z")
            assert visible.items[1] == second.items[0]
            earlier = await events.events_history(actor, session, q="AX14VAN", to="2026-07-01T23:04Z")
            assert earlier.items[0]["id"] == str(first.id)
            assert "vehicle_description" not in earlier.items[0]
        assert repeat.raw_payload == {}


async def test_formatted_registration_search_and_literal_wildcards(monkeypatch):
    monkeypatch.setattr(access, "get_runtime_config", _site_config)
    actor = await synthetic_user()
    stamp = datetime.now(UTC) - timedelta(minutes=5)
    async with AsyncSessionLocal() as session:
        for plate, source in [("AB12 CDE", "Camera%__7"), ("QQ19 XXZ", "CameraXYZ7")]:
            visit = AccessEvent(id=uuid4(), registration_number=plate, decision=AccessDecision.DENIED,
                direction=AccessDirection.DENIED, occurred_at=stamp, confidence=1, source=source,
                timing_classification=TimingClassification.NORMAL)
            session.add_all([visit, MovementSagaRecord(idempotency_key=plate, registration_number=plate, source=source,
                state=MovementSagaState.COMPLETED, occurred_at=stamp, access_event=visit, decision=visit.decision,
                direction=visit.direction), Anomaly(event=visit, severity=AnomalySeverity.WARNING,
                anomaly_type=AnomalyType.UNAUTHORIZED_PLATE, message=source, created_at=stamp)])
        await session.flush()
        for q in ("ab12 cde", "AB12CDE", "camera%__7", "era%__", "CAMERA%"):
            for items in (
                (await events.events_history(actor, session, q=q)).items,
                (await access.movements_history(actor, session, q=q)).items,
                (await events.alerts_history(actor, session, q=q)).items,
                await events.list_alerts(actor, session, q=q),
            ):
                assert [item["registration_number"] for item in items] == ["AB12 CDE"]

@pytest.mark.parametrize("direction,source,label", [
    (AccessDirection.ENTRY, "operator_reported_backfill", "Manual arrival"),
    (AccessDirection.EXIT, "operator_reported_backfill", "Manual departure"),
    (AccessDirection.ENTRY, "unifi_protect_restart_backfill", "Historical arrival"),
    (AccessDirection.EXIT, "unifi_protect_lpr_reconciliation", "Historical departure"),
])
async def test_activity_describes_how_history_was_recorded(direction, source, label):
    from app.models import Person, Vehicle
    from app.services.access.activity import activity_detail

    async with AsyncSessionLocal() as session:
        person = Person(display_name="Alex")
        vehicle = Vehicle(registration_number="SYNTH01", owner=person)
        session.add(vehicle)
        await session.flush()
        event = AccessEvent(registration_number=vehicle.registration_number, person_id=person.id, vehicle_id=vehicle.id,
            source=source, occurred_at=datetime.now(UTC), direction=direction, decision=AccessDecision.GRANTED, confidence=0)
        session.add(MovementSagaRecord(access_event=event, source=source, idempotency_key=str(uuid4()),
            occurred_at=event.occurred_at, direction=direction, decision=event.decision, state=MovementSagaState.COMPLETED,
            registration_number=event.registration_number, admission_status="historical", presence_committed=True))
        await session.flush()
        for admin in (False, True):
            detail = await activity_detail(session, event.id, admin=admin)
            assert detail["outcome"] == "historical" and ("evidence" in detail) == admin
            story = detail["activity"]
            assert story.title == f"Alex · {label}"
            texts = [step.text for step in story.steps]
            where = "inside" if direction == AccessDirection.ENTRY else "away"
            assert f"Presence was updated to {where}." in texts
            if label.startswith("Manual"):
                assert "Recorded manually. No device command was issued." in texts
                assert not any("camera" in text.lower() for text in texts)
            else:
                assert "Recovered from camera history. No device command was issued." in texts


async def test_missing_or_contradictory_records_never_claim_a_verified_arrival(monkeypatch):
    from app.services.access.activity import activity_detail

    monkeypatch.setattr(access, "get_runtime_config", _site_config)
    actor = await synthetic_user()
    stamp = datetime.now(UTC) - timedelta(minutes=15)
    plate = "CONFLICT" + uuid4().hex[:8]
    async with AsyncSessionLocal() as session:
        event = AccessEvent(registration_number=plate, direction=AccessDirection.ENTRY, decision=AccessDecision.GRANTED,
                            confidence=1, source="synthetic", occurred_at=stamp,
                            timing_classification=TimingClassification.NORMAL)
        movement = MovementSagaRecord(idempotency_key=plate, registration_number=plate, source="synthetic",
            state=MovementSagaState.COMPLETED, occurred_at=stamp, decision=AccessDecision.GRANTED,
            direction=AccessDirection.ENTRY, admission_status="verified", admission_evidence={"proof": True})
        session.add_all([event, movement])
        for decision, direction in [(None, None), (AccessDecision.DENIED, AccessDirection.DENIED),
                                    (AccessDecision.GRANTED, AccessDirection.EXIT)]:
            if decision:
                movement.access_event, movement.decision, movement.direction = event, decision, direction
            await session.flush()
            assert not (await access.movements_history(actor, session, q=plate, category="confirmed")).items
            assert (await access.movements_history(actor, session, q=plate, category="unknown")).items[0]["id"] == str(movement.id)
            detail = await activity_detail(session, event.id, admin=False)
            assert detail["outcome"] == "unknown" and "uncertain" in detail["activity"].title
            assert not any(step.tone == "confirmed" for step in detail["activity"].steps)
        # A stored backfill marker can survive longer than a movement journal.
        movement.access_event = None
        event.raw_payload = {"backfill": {"hardware_actions_suppressed": True}}
        await session.flush()
        detail = await activity_detail(session, event.id, admin=False)
        assert detail["outcome"] == "historical" and "Historical" in detail["activity"].title


async def test_completed_denials_and_closed_issue_counts_from_audit(monkeypatch):
    """Match the audit counts with synthetic records only."""
    monkeypatch.setattr(access, "get_runtime_config", _site_config)
    family, admin = await synthetic_user(UserRole.STANDARD), await synthetic_user()
    tag, now = "AUD" + uuid4().hex[:6].upper(), datetime.now(UTC)
    async with AsyncSessionLocal() as session:
        for index in range(36):
            denied = index < 33
            plate = tag + str(index)
            event = AccessEvent(registration_number=plate, direction=AccessDirection.DENIED if denied else AccessDirection.EXIT,
                decision=AccessDecision.DENIED if denied else AccessDecision.GRANTED, confidence=1, source="fixture",
                timing_classification=TimingClassification.NORMAL, occurred_at=now)
            movement = MovementSagaRecord(idempotency_key=plate, registration_number=plate, source="fixture",
                state=MovementSagaState.COMPLETED, access_event=event, decision=event.decision, direction=event.direction,
                admission_status="denied" if denied else "not_required", occurred_at=now)
            session.add_all([event, movement, Anomaly(event=event, anomaly_type=AnomalyType.OPERATIONAL,
                severity=AnomalySeverity.WARNING, message="Reviewed issue", resolved_at=now)])
        await session.flush()
        visits = (await events.events_history(family, session, q=tag)).items
        assert len(visits) == 36 and sum(v["outcome"] == "denied" for v in visits) == 33
        assert all(v["anomaly_count"] == 1 and not v["open_anomaly_count"] and v["movement_saga"] is None for v in visits)
        assert not (await events.events_history(family, session, q=tag, category="attention")).items
        assert len((await access.movements_history(admin, session, q=tag, category="denied")).items) == 33
        assert not (await access.movements_history(admin, session, q=tag, category="confirmed")).items
