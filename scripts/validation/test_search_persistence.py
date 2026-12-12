"""Search ordering, links and privacy using the real PostgreSQL expressions."""
from test_recovery_boundaries import isolated_resources as isolated_resources

from datetime import UTC, datetime, timedelta
import json

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event

from app.api.dependencies import current_user
from app.api.v1.search import router
from app.db.session import AsyncSessionLocal, engine
from app.models import (
    AccessEvent, Anomaly, AutomationRule, Group, NotificationRule, Person, Schedule,
    User, Vehicle, VehiclePersonAssignment, VisitorPass,
)
from app.models.enums import AccessDecision, AccessDirection, AnomalySeverity, AnomalyType, GroupCategory, UserRole


pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 10, 8, 12, tzinfo=UTC)


async def search(q, *, role=UserRole.STANDARD, limit=12):
    app = FastAPI()
    app.include_router(router, prefix="/api/v1/search")
    app.dependency_overrides[current_user] = lambda: User(role=role)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/v1/search", params={"q": q, "limit": limit})
        assert response.status_code == 200
        return response.json()


async def test_rank_before_cutoff_and_hydrate_only_winners(isolated_resources):
    async with AsyncSessionLocal() as session:
        session.add_all(Person(display_name=f"A {i:04d} Zebra") for i in range(450))
        session.add_all([Person(display_name="Zebra"), Person(display_name="Zebra family"),
                         Person(display_name="Literal %_"), Person(display_name="Axyz")])
        await session.commit()
    statements = []
    def capture(_conn, _cursor, sql, parameters, _context, _many):
        statements.append((sql, parameters))
    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        results = await search("Zebra", limit=2)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)
    assert [item["label"] for item in results] == ["Zebra", "Zebra family"]
    assert len(statements) <= 4
    assert "LIMIT" in statements[0][0]
    assert all("photo_data" not in sql and "password_hash" not in sql for sql, _ in statements)
    assert all(len(params) <= 2 for _, params in statements[1:])
    assert [item["label"] for item in await search("%_")] == ["Literal %_"]


async def test_directory_owner_links_and_normalized_plate(isolated_resources):
    group = Group(name="Family", category=GroupCategory.FAMILY)
    schedule = Schedule(name="Always Allow", time_blocks={"monday": [["00:00", "23:59"]]})
    owner = Person(display_name="Jason Smith", first_name="Jason", last_name="Smith", group=group, schedule=schedule)
    second = Person(display_name="Jason Taylor", first_name="Jason", last_name="Taylor")
    vehicle = Vehicle(registration_number="MD25VNO", owner=owner, schedule=schedule, make="Tesla", model="Model Y")
    async with AsyncSessionLocal() as session:
        session.add_all([VehiclePersonAssignment(person=second, vehicle=vehicle),
                         VehiclePersonAssignment(person=owner, vehicle=vehicle),
                         VisitorPass(visitor_name="Guest", expected_time=NOW, number_plate="MD25VNO")])
        await session.commit()
    by_name = await search("Jas")
    assert [r["label"] for r in by_name] == ["Jason Smith", "Jason Taylor", "MD25VNO"]
    assert by_name[0]["target"]["view"] == "people"
    by_plate = await search("md-2")
    assert [r["type"] for r in by_plate] == ["vehicle", "visitor_pass", "person", "person"]
    assert by_plate[0]["label"] == by_plate[0]["filter_value"] == "MD25VNO"
    assert (await search("Family"))[0]["type"] == "person"
    assert {r["type"] for r in await search("Always Allow")} == {"schedule", "person", "vehicle"}


async def test_legacy_plate_format_and_external_admission_use_the_same_public_labels(isolated_resources):
    owner = Person(display_name="Riley")
    async with AsyncSessionLocal() as session:
        session.add_all([
            Vehicle(registration_number="xy-35 ABC", owner=owner),
            Anomaly(anomaly_type=AnomalyType.UNAUTHORIZED_PLATE, severity=AnomalySeverity.WARNING,
                    message="Unauthorised Plate, Admitted Externally", context={"registration_number": "EXT01"}),
        ])
        await session.commit()
    assert [r["type"] for r in await search("XY35abc")] == ["vehicle", "person"]
    [alert] = await search("EXT01")
    assert alert["subtitle"] == "Unauthorised Plate, Admitted Externally"
    assert "denied" not in json.dumps(alert).lower()


async def test_history_ties_are_newest_first_with_exact_visit_and_alert_links(isolated_resources):
    trips = [AccessEvent(registration_number="SYNTH01", decision=AccessDecision.GRANTED,
                         direction=AccessDirection.ENTRY, source="synthetic", confidence=1,
                         raw_payload={"visitor_pass": {"visitor_name": "Guest"}, "private": "private-evidence"},
                         occurred_at=NOW+timedelta(minutes=i)) for i in range(2)]
    alert = Anomaly(event=trips[0], anomaly_type=AnomalyType.OPERATIONAL, severity=AnomalySeverity.WARNING,
                    message="Gate did not open", context={"registration_number": {"private": "private-evidence"}})
    async with AsyncSessionLocal() as session:
        session.add_all([*trips, alert])
        await session.commit()
    matches = await search("SYNTH01")
    assert [item["target"] for item in matches] == [
        *[{"view": "activity", "route_search": f"?event={trip.id}"} for trip in reversed(trips)],
        {"view": "alerts", "route_search": f"?alert={alert.id}"},
    ]
    assert "Guest" in json.dumps(matches)
    assert "private-evidence" not in json.dumps(matches)
    assert not await search("private-evidence")
    assert "private-evidence" not in json.dumps(await search("Gate did not open"))


async def test_search_admin_visibility_and_exclusion_of_secrets(isolated_resources):
    secret = "synthetic-secret-value"
    async with AsyncSessionLocal() as session:
        session.add_all([
            AutomationRule(name="Garage Lockdown", is_active=True, triggers=[], trigger_keys=["gate.opened"],
                           conditions=[], actions=[{"type": "webhook", "config": {"token": secret}}]),
            NotificationRule(name="Garage Alert", trigger_event="gate.opened", conditions=[],
                             actions=[{"type": "mobile", "config": {"apprise_urls": secret}}], is_active=True),
            User(username="garage-admin", first_name="Garage", last_name="Admin", full_name="Garage Admin",
                 password_hash=secret, role=UserRole.ADMIN, is_active=True),
            Person(display_name="Owner", home_assistant_mobile_app_notify_service="notify.mobile_app_private"),
        ])
        await session.commit()
    assert await search("Garage") == []
    assert await search("mobile_app_private") == []
    payload = await search("Garage", role=UserRole.ADMIN)
    assert {"user", "automation_rule", "notification_rule"} == {item["type"] for item in payload}
    assert secret not in json.dumps(payload)
    assert not await search(secret, role=UserRole.ADMIN)
