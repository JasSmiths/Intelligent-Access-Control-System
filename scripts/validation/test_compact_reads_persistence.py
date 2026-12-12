"""Compact presence/forecast parity on disposable PostgreSQL only."""

import uuid
from zoneinfo import ZoneInfo
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import event, insert

from app.db.session import AsyncSessionLocal, engine
from app.models import AccessEvent, Person, Presence, Vehicle, VehiclePersonAssignment
from app.models.enums import AccessDecision, AccessDirection, PresenceState
from app.services.expected_presence import (
    HistoricalPresenceEvent,
    build_expected_presence_payload,
    expected_presence_summary_today,
    expected_presence_today,
    historical_presence_events_in_session,
)
from app.services.presence_reads import (
    list_presence_in_session,
    presence_summary_in_session,
)

pytest_plugins = ("test_recovery_boundaries",)
pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 10, 8, 12, tzinfo=UTC)


@pytest_asyncio.fixture(autouse=True)
async def compact_resources(isolated_resources):
    yield


def observation(index, *, vehicle_id=None, person_id=None, plate=None, at=NOW, **values):
    return {"id": uuid.UUID(int=index), "registration_number": plate or f"SYN{index:08d}",
            "vehicle_id": vehicle_id, "person_id": person_id, "occurred_at": at,
            "direction": AccessDirection.ENTRY, "decision": AccessDecision.GRANTED,
            "confidence": .99, "source": "synthetic-compact", "raw_payload": {"unused": "x" * 4096},
            "created_at": NOW, **values}


async def save(*objects, observations=()):
    async with AsyncSessionLocal() as session:
        session.add_all(objects)
        await session.flush()
        if observations:
            await session.execute(insert(AccessEvent), observations)
        await session.commit()


def capture_sql():
    statements = []
    def before(_connection, _cursor, statement, parameters, _context, _many):
        statements.append((statement, parameters))
    event.listen(engine.sync_engine, "before_cursor_execute", before)
    return statements, before


async def test_presence_public_population_order_and_internal_global_counts_one_snapshot():
    names = ["Éva", "Zed", "alpha", "😀 Person", "Alpha", "Ána", "beta", "éva", "Omega"]
    people = [Person(id=uuid.UUID(int=100 + index), display_name=name,
                     profile_photo_data_url="data:image/png;base64," + "A" * 4096) for index, name in enumerate(names)]
    people += [Person(id=uuid.UUID(int=200 + index), display_name=f"Other {index}") for index in range(5)]
    states = [PresenceState.PRESENT] * len(names) + [PresenceState.EXITED] * 3 + [PresenceState.UNKNOWN] * 2
    rows = [Presence(person_id=person.id, state=state, last_changed_at=NOW,
                     updated_at=NOW + timedelta(seconds=index)) for index, (person, state) in enumerate(zip(people, states))]
    await save(*people, *rows)
    statements, listener = capture_sql()
    try:
        async with AsyncSessionLocal() as session:
            public = await list_presence_in_session(session)
            statements.clear()
            summary = await presence_summary_in_session(session, timezone=ZoneInfo("Europe/London"), now=NOW)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)
    assert [row["person_id"] for row in public] == [str(person.id) for person in reversed(people)]
    assert len(public) == 14 and all(set(row) == {"person_id", "display_name", "state", "last_changed_at"} for row in public)
    assert summary["counts"] == {"total": 14, "present": 9, "exited": 3, "unknown": 2}
    assert [row["display_name"] for row in summary["inside"]["people"]] == sorted(names, key=lambda name: name.encode("utf-8"))[:6]
    assert summary["inside"]["hidden"] == 3
    assert len(statements) == 1 and "count(*)" in statements[0][0].lower()
    assert "profile_photo_data_url" not in statements[0][0] and "COLLATE \"C\"" in statements[0][0]


async def test_presence_empty_and_equal_name_timestamp_ties():
    async with AsyncSessionLocal() as session:
        empty = await presence_summary_in_session(session, timezone=ZoneInfo("Europe/London"), now=NOW)
    assert empty == {"counts": {"total": 0, "present": 0, "exited": 0, "unknown": 0}, "tracked": 0,
                     "inside": {"people": [], "hidden": 0}, "exited_today": {"people": [], "hidden": 0}}
    people = [Person(id=uuid.UUID(int=index), display_name="Same") for index in (1, 2, 3)]
    rows = [Presence(person_id=person.id, state=PresenceState.PRESENT, last_changed_at=None,
                     updated_at=NOW + timedelta(seconds=(index == 2))) for index, person in enumerate(people)]
    await save(*people, *rows)
    async with AsyncSessionLocal() as session:
        summary = await presence_summary_in_session(session, timezone=ZoneInfo("Europe/London"), now=NOW)
    assert [item["person_id"] for item in summary["inside"]["people"]] == [str(people[2].id), str(people[0].id), str(people[1].id)]


async def test_forecast_recorded_identity_precedes_deduplicated_single_active_fallback():
    direct, owner, inactive, ambiguous = [Person(id=uuid.uuid4(), display_name=name, is_active=active)
        for name, active in (("Recorded", True), ("Current owner", True), ("Inactive", False), ("Other", True))]
    single = Vehicle(id=uuid.uuid4(), registration_number="SINGLE", person_id=owner.id, is_active=False)
    shared = Vehicle(id=uuid.uuid4(), registration_number="SHARED", person_id=owner.id)
    inactive_only = Vehicle(id=uuid.uuid4(), registration_number="INACTIVE", person_id=inactive.id)
    assignments = [VehiclePersonAssignment(vehicle_id=single.id, person_id=owner.id),
                   VehiclePersonAssignment(vehicle_id=single.id, person_id=inactive.id),
                   VehiclePersonAssignment(vehicle_id=shared.id, person_id=ambiguous.id)]
    rows = [observation(1, vehicle_id=shared.id, person_id=direct.id),
            observation(2, vehicle_id=single.id),
            observation(3, vehicle_id=shared.id),
            observation(4, vehicle_id=single.id, person_id=inactive.id),
            observation(5, vehicle_id=inactive_only.id),
            observation(6, vehicle_id=single.id, decision=AccessDecision.DENIED),
            observation(7, person_id=direct.id, direction=AccessDirection.DENIED)]
    await save(direct, owner, inactive, ambiguous, single, shared, inactive_only, *assignments, observations=rows)
    statements, listener = capture_sql()
    try:
        async with AsyncSessionLocal() as session:
            hydrated = []
            event.listen(session.sync_session, "loaded_as_persistent", lambda _session, row: hydrated.append(row))
            history = await historical_presence_events_in_session(session, window_start=NOW - timedelta(days=1), generated_at=NOW)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", listener)
    assert sorted((row.person_id, row.display_name) for row in history) == sorted([(str(direct.id), "Recorded"), (str(owner.id), "Current owner")])
    assert not hydrated and len(statements) == 1
    sql = statements[0][0].lower()
    assert "union" in sql and "count(*)" in sql
    assert all(column not in sql for column in ("raw_payload", "profile_photo_data_url", "vehicle_photo_data_url", "information_outcome", "snapshot_path"))


@pytest.mark.parametrize("zone,now", [("Europe/London", datetime(2026, 3, 30, 8, tzinfo=UTC)),
                                      ("America/New_York", datetime(2026, 11, 2, 9, tzinfo=UTC))])
async def test_forecast_horizon_dst_and_internal_summary_preserve_predictor(zone, now):
    from datetime import time
    local = now.astimezone(ZoneInfo(zone))
    window = datetime.combine(local.date() - timedelta(weeks=12), time.min, tzinfo=ZoneInfo(zone)).astimezone(UTC)
    people = [Person(id=uuid.uuid4(), display_name=f"Synthetic {index}") for index in range(7)]
    rows = [observation(index + 1, person_id=person.id, at=now) for index, person in enumerate(people)]
    rows += [observation(100, person_id=people[0].id, at=window),
             observation(101, person_id=people[0].id, at=window - timedelta(microseconds=1)),
             observation(102, person_id=people[0].id, at=now + timedelta(microseconds=1))]
    await save(*people, observations=rows)
    historical = [HistoricalPresenceEvent(str(person.id), person.display_name, now, AccessDirection.ENTRY) for person in people]
    historical += [HistoricalPresenceEvent(str(people[0].id), people[0].display_name, window, AccessDirection.ENTRY)]
    expected = build_expected_presence_payload(historical, target_date=local.date(), timezone_name=zone, generated_at=now)
    async with AsyncSessionLocal() as session:
        full = await expected_presence_today(session, timezone_name=zone, now=now)
        summary = await expected_presence_summary_today(session, timezone_name=zone, now=now)
    assert full == expected
    assert summary == {**expected, "people": expected["people"][:6], "hidden": max(expected["count"] - 6, 0)}
    assert len(summary["people"]) == 6 and summary["count"] == 7 and summary["hidden"] == 1


@pytest.mark.parametrize(("start", "hours"), [
    (datetime(2026, 3, 29, 0, tzinfo=UTC), 23),
    (datetime(2026, 10, 24, 23, tzinfo=UTC), 25),
])
async def test_directory_population_and_unique_identified_exits_in_site_day(start, hours):
    people = [Person(id=uuid.UUID(int=100 + i), display_name=f"Person {i}") for i in range(10)]
    end = start + timedelta(hours=hours)

    def trip(i, who, when):
        return observation(i + 200, person_id=people[who].id if who is not None else None,
                           at=when) | {"direction": AccessDirection.EXIT}

    # 60 more trips by one person must not push the other people off the dashboard.
    trips = [trip(i, i, start + timedelta(seconds=i)) for i in range(7)]
    trips += [trip(i, 0, start + timedelta(minutes=i)) for i in range(10, 70)]
    trips += [trip(90, 7, start - timedelta(seconds=1)), trip(91, 8, end),
              trip(92, 9, start) | {"decision": AccessDecision.DENIED},
              trip(93, None, start), trip(94, 0, end - timedelta(minutes=1)),
              observation(295, person_id=people[0].id, at=end - timedelta(seconds=1))]
    await save(*people, Presence(person_id=people[0].id, state=PresenceState.PRESENT), observations=trips)
    async with AsyncSessionLocal() as session:
        summary = await presence_summary_in_session(
            session, timezone=ZoneInfo("Europe/London"), now=end - timedelta(seconds=1))
    assert summary["tracked"] == 10 and summary["counts"]["total"] == 1
    assert summary["inside"]["people"][0]["person_id"] == str(people[0].id)
    exits = summary["exited_today"]
    assert exits["hidden"] == 1
    assert [item["display_name"] for item in exits["people"]] == [f"Person {i}" for i in (0, 6, 5, 4, 3, 2)]
    assert datetime.fromisoformat(exits["people"][0]["last_changed_at"]) == end - timedelta(minutes=1)
