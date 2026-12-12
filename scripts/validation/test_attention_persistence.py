"""Operational alerts share durable receipts and one optional household delivery plan."""
from test_recovery_boundaries import isolated_resources as isolated_resources

import asyncio
from datetime import UTC, datetime
import json
from types import SimpleNamespace
import uuid
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.db.session import AsyncSessionLocal
from app.models import Anomaly, NotificationRule, NotificationRun
from app.services import notifications
from app.services.attention import Problem, report_problem, resolve_problem
from app.services.event_bus import RealtimeEvent
from app.services.integration_attention import record_connection_status
from app.services.notification_runs import NotificationRunStore
from app.services.workflows.catalog import ATTENTION_TRIGGER

pytestmark = pytest.mark.asyncio
PHONE_A = "home_assistant_mobile:notify.mobile_app_a"
PHONE_B = "home_assistant_mobile:notify.mobile_app_b"


@pytest_asyncio.fixture(autouse=True)
async def clear_and_guard(isolated_resources, monkeypatch):
    async with AsyncSessionLocal() as session:
        await session.execute(text("TRUNCATE anomalies, notification_rules CASCADE"))
        await session.commit()
    runtime = SimpleNamespace(apprise_urls="", home_assistant_default_media_player=None)
    monkeypatch.setattr(notifications, "get_runtime_config", AsyncMock(return_value=runtime))


def rule(trigger=ATTENTION_TRIGGER, *, phones=None):
    return NotificationRule(name="Synthetic " + trigger, trigger_event=trigger,
        conditions=[], actions=[{"type": "mobile", "message_template": "@Message",
        "target_mode": "selected" if phones else "all", "target_ids": phones or []}], is_active=True)


async def rows(model):
    async with AsyncSessionLocal() as session:
        return (await session.scalars(select(model))).all()


async def test_console_is_automatic_and_delivery_requires_exactly_one_opt_in():
    origin = uuid.uuid4()
    async def report():
        async with AsyncSessionLocal() as session:
            inserted = await report_problem(session, Problem.GATE, origin, "Gate failed.", queue=NotificationRunStore())
            await session.commit()
            return inserted

    assert sorted(await asyncio.gather(report(), report())) == [False, True]
    assert not await rows(NotificationRun)
    assert len(await rows(Anomaly)) == 1
    async with AsyncSessionLocal() as session:
        session.add(rule())
        await session.commit()
        session.add(rule())
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()
        assert await resolve_problem(session, Problem.GATE, origin, "Gate confirmed.")
        await session.commit()
    assert not await report()
    assert not await rows(NotificationRun)
    assert (await rows(Anomaly))[0].resolved_at is not None


def status(kind, **facts):
    return RealtimeEvent(kind, facts, datetime.now(UTC).isoformat())


@pytest.mark.parametrize("phones", [[PHONE_A, PHONE_B], None, [PHONE_A]])
async def test_connections_share_one_incident_and_specific_recipients_win(monkeypatch, phones):
    async with AsyncSessionLocal() as session:
        session.add_all([rule(phones=phones), rule("integration_degraded", phones=[PHONE_A])])
        await session.commit()
    failed = status("home_assistant.status", configured=True, connected=False, degraded=True,
                    last_error="synthetic-secret", integration_reason="synthetic-secret")
    await asyncio.gather(record_connection_status(failed), record_connection_status(failed))
    (run,) = await rows(NotificationRun)
    (incident,) = await rows(Anomaly)
    assert "synthetic-secret" not in json.dumps([run.context, incident.context, incident.message])
    assert run.trigger_event == "integration_degraded"
    service = notifications.NotificationService()
    monkeypatch.setattr(service.recipients, "all_home_assistant_mobile_targets",
        AsyncMock(return_value=["notify.mobile_app_a", "notify.mobile_app_b"]))
    specific, household = await service.prepare_delivery_plan(run)
    assert specific["action"]["target_ids"] == [PHONE_A]
    assert household["rule"]["trigger_event"] == ATTENTION_TRIGGER
    if phones == [PHONE_A]:
        assert household["state"] == "skipped" and household["reason"] == "destination_already_covered"
    else:
        assert household["action"]["target_ids"] == [PHONE_B]
    async with AsyncSessionLocal() as session:
        assert await service.authorize_attempt(session, run.context, run.id,
            action=household["action"], item=household) is None
    await record_connection_status(status("home_assistant.status", configured=True, connected=True, degraded=False))
    async with AsyncSessionLocal() as session:
        recovered = await session.get(Anomaly, incident.id)
        assert recovered.resolved_at and "reconnected" in recovered.resolution_note
        skip = await service.authorize_attempt(session, run.context, run.id,
            action=household["action"], item=household)
        assert skip.action_skip == "attention_resolved"
    await record_connection_status(failed)
    assert len(await rows(Anomaly)) == len(await rows(NotificationRun)) == 2


async def test_protect_and_device_streams_require_authoritative_recovery():
    protect = "protect.connection.changed"
    await record_connection_status(status(protect, configured=False, connected=False))
    await record_connection_status(status(protect, configured=True, connected=True, websocket_states={"first": "unknown"}))
    assert not await rows(Anomaly)
    await record_connection_status(status(protect, configured=True, connected=True, websocket_states={"first": "auth_failed"}))
    await record_connection_status(status(protect, configured=True, connected=True, realtime_connected=False))
    def stream(reason, ok):
        return status("access_device.status", reason="esphome." + reason,
            status={"state_stream_status": {"esphome": {"connected": True, "devices": [{"connected": ok}]}}})
    await record_connection_status(stream("disconnected", False))
    await record_connection_status(stream("connected", False))
    assert len([row for row in await rows(Anomaly) if not row.resolved_at]) == 2
    await record_connection_status(stream("connected", True))
    await record_connection_status(status(protect, configured=True, connected=True, realtime_connected=True))
    assert all(row.resolved_at for row in await rows(Anomaly))


async def test_failed_notice_produces_console_issue_without_recursive_delivery():
    async with AsyncSessionLocal() as session:
        session.add(rule(phones=[PHONE_A]))
        await session.flush()
        await report_problem(session, Problem.DEVICE, uuid.uuid4(), "Door failure.", queue=NotificationRunStore())
        await session.commit()
    (run,) = await rows(NotificationRun)
    store = NotificationRunStore()
    claim = await store.claim(run.id)
    await store.hold(run.id, claim.claim_token, "synthetic_failure")
    assert len(await rows(NotificationRun)) == 1
    assert {alert.context["problem"] for alert in await rows(Anomaly)} == {"notification", "device"}
