"""Console mutation contracts against PostgreSQL; only for the isolated harness."""

import os
from pathlib import Path
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select, func

assert {p.name for p in Path("/sys/class/net").iterdir()} == {"lo"}
assert "@127.0.0.1:5432/iacs_validation_" in os.environ.get("IACS_DATABASE_URL", "")
pytestmark = pytest.mark.asyncio

from app.api.dependencies import current_user
from app.api.v1 import visitor_passes as api
from app.db.session import AsyncSessionLocal, engine
from app.models import VisitorPass, AuditLog
from test_support.users import synthetic_user
from app.models.enums import UserRole
from app.services import action_confirmations, visitor_passes as owner
from app.services.telemetry import actor_from_user


@pytest_asyncio.fixture(autouse=True)
async def isolated(monkeypatch):

    async def publish(*args, **kw):
        pass

    monkeypatch.setattr(owner.event_bus, "publish", publish)
    yield
    await engine.dispose()


async def call(action, actor, data=None, row_id=None, confirmed=True, reviewed=None):
    data = dict(data or {})
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1/visitor-passes")
    app.dependency_overrides[current_user] = lambda: actor
    if confirmed:
        payload = dict(data if reviewed is None else reviewed)
        if row_id:
            payload["pass_id"] = str(row_id)
        async with AsyncSessionLocal() as s:
            c = await action_confirmations.create_action_confirmation(
                s, user=actor, action="visitor_pass." + action, payload=payload
            )
        data["confirmation_token"] = c["confirmation_token"]
    url = (
        "/api/v1/visitor-passes"
        + (f"/{row_id}" if row_id else "")
        + ("/cancel" if action == "cancel" else "")
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://synthetic"
    ) as client:
        response = await client.request({"update": "PATCH", "delete": "DELETE"}.get(action, "POST"), url, json=data)
    if response.status_code >= 400:
        return {"error": response.json()["detail"]}
    return {"visitor_pass": response.json() if response.content else None}


def values():
    return {
        "visitor_name": " Synthetic Visitor ",
        "expected_time": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
        "window_minutes": 30,
        "visitor_phone": "447700900123",
        "number_plate": "SYNTHETIC1",
    }


async def audits(actor):
    async with AsyncSessionLocal() as s:
        return (
            await s.scalars(
                select(AuditLog)
                .where(AuditLog.actor_user_id == actor.id, AuditLog.action.like("visitor_pass.%"))
                .order_by(AuditLog.timestamp)
            )
        ).all()


async def test_pass_crud_shared_fields_actor_and_phone_clear():
    actor = await synthetic_user()
    data = values()
    created = await call("create", actor, data)
    row = created["visitor_pass"]
    assert row["visitor_name"] == "Synthetic Visitor"
    updated = await call("update", actor, {"visitor_phone": ""}, row["id"])
    assert updated["visitor_pass"].get("visitor_phone") is None
    async with AsyncSessionLocal() as s:
        persisted = await s.get(VisitorPass, uuid.UUID(row["id"]))
        assert persisted.visitor_phone is None
    cancelled = await call("cancel", actor, {"reason": "synthetic test"}, row["id"])
    assert cancelled["visitor_pass"]["status"] == "cancelled"
    rows = await audits(actor)
    assert [r.action for r in rows] == [
        "visitor_pass.create",
        "visitor_pass.update",
        "visitor_pass.cancel",
    ]
    assert all(r.actor == actor_from_user(actor) for r in rows)
    assert rows[1].diff["old"]["visitor_phone"] == "447700900123"
    assert rows[1].diff["new"]["visitor_phone"] is None


async def test_pass_preview_has_no_mutation():
    actor = await synthetic_user()
    result = await call("create", actor, values(), confirmed=False)
    assert result.get("error") or result.get("requires_confirmation")
    assert await audits(actor) == []
    async with AsyncSessionLocal() as s:
        assert (
            await s.scalar(
                select(func.count())
                .select_from(VisitorPass)
                .where(VisitorPass.created_by_user_id == actor.id)
            )
            == 0
        )


async def test_pass_audit_failure_rolls_back(monkeypatch):
    actor = await synthetic_user()

    async def fail(*args, **kw):
        raise RuntimeError("synthetic audit failure")

    monkeypatch.setattr(owner, "write_audit_log", fail)
    assert "error" in await call("create", actor, values())
    async with AsyncSessionLocal() as s:
        assert (
            await s.scalar(
                select(func.count())
                .select_from(VisitorPass)
                .where(VisitorPass.created_by_user_id == actor.id)
            )
            == 0
        )


async def test_pass_realtime_failure_keeps_committed_success(monkeypatch):
    actor = await synthetic_user()

    async def fail(*args, **kw):
        raise RuntimeError("synthetic realtime failure")

    monkeypatch.setattr(owner.event_bus, "publish", fail)
    result = await call("create", actor, values())
    assert "visitor_pass" in result
    assert len(await audits(actor)) == 1




from app.api.v1 import notifications as notification_api
from app.models import NotificationRule
from app.services import notification_rules


def notification_values():
    return {
        "name": " Synthetic Workflow ",
        "trigger_event": "authorized_entry",
        "conditions": [],
        "actions": [
            {"type": "in_app", "title_template": "@Subject", "message_template": "@Message"}
        ],
        "is_active": False,
    }


async def notification_call(action, actor, data=None, row_id=None, confirmed=True):
    data = dict(data or {})
    app = FastAPI()
    app.include_router(notification_api.router, prefix="/api/v1/notifications")
    app.dependency_overrides[current_user] = lambda: actor
    if confirmed:
        payload = {**data, "rule_id": str(row_id)} if row_id else data
        async with AsyncSessionLocal() as s:
            c = await action_confirmations.create_action_confirmation(
                s, user=actor, action="notification_rule." + action, payload=payload
            )
        data["confirmation_token"] = c["confirmation_token"]
    url = "/api/v1/notifications/rules" + (f"/{row_id}" if row_id else "")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://synthetic"
    ) as client:
        response = await client.request(
            {"create": "POST", "update": "PATCH", "delete": "DELETE"}[action], url, json=data
        )
    if response.status_code >= 400:
        return {"error": response.json()["detail"]}
    return {"workflow": response.json() if response.content else None}




async def test_notification_mutation_audits_and_fields():
    actor = await synthetic_user()
    created = await notification_call("create", actor, notification_values())
    row = created["workflow"]
    assert row["name"] == "Synthetic Workflow"
    assert row["is_active"] is False
    updated = await notification_call("update", actor, {"name": "Renamed"}, row["id"])
    assert updated["workflow"]["name"] == "Renamed"
    assert updated["workflow"]["actions"] == row["actions"]
    await notification_call("delete", actor, row_id=row["id"])
    async with AsyncSessionLocal() as s:
        assert await s.get(NotificationRule, uuid.UUID(row["id"])) is None
        rows = (
            await s.scalars(
                select(AuditLog)
                .where(
                    AuditLog.actor_user_id == actor.id, AuditLog.action.like("notification_rule.%")
                )
                .order_by(AuditLog.timestamp)
            )
        ).all()
    assert [x.action for x in rows] == [
        "notification_rule.create",
        "notification_rule.update",
        "notification_rule.delete",
    ]
    assert all(x.actor == actor_from_user(actor) and x.metadata_["source"] == "api" for x in rows)


@pytest.mark.parametrize("changes", [{"name": "   "}, {"name": "x" * 161}, {"actions": []}])
async def test_notification_invalid_update_preserves_row(changes):
    actor = await synthetic_user()
    row = (await notification_call("create", actor, notification_values()))["workflow"]
    result = await notification_call("update", actor, changes, row["id"])
    assert "error" in result
    async with AsyncSessionLocal() as s:
        persisted = await s.get(NotificationRule, uuid.UUID(row["id"]))
        assert persisted.name == row["name"]
        assert persisted.actions == row["actions"]


@pytest.mark.parametrize("action", ["create", "update", "delete"])
async def test_notification_audit_failure_is_atomic(action, monkeypatch):
    actor = await synthetic_user()
    data = notification_values()
    async with AsyncSessionLocal() as s:
        row = await notification_rules.create_rule(s, data, user=actor, source="api")

    async def fail(*args, **kw):
        raise RuntimeError("synthetic audit failure")

    monkeypatch.setattr(notification_rules, "write_audit_log", fail)
    async with AsyncSessionLocal() as s:
        with pytest.raises(RuntimeError):
            if action == "create":
                await notification_rules.create_rule(
                    s, {**data, "name": "No commit"}, user=actor, source="api"
                )
            elif action == "update":
                await notification_rules.update_rule(
                    s, row.id, {"name": "No commit"}, user=actor, source="api"
                )
            else:
                await notification_rules.delete_rule(s, row.id, user=actor, source="api")
    async with AsyncSessionLocal() as s:
        persisted = await s.get(NotificationRule, row.id)
        assert persisted.name == row.name
        assert (
            await s.scalar(
                select(func.count())
                .select_from(NotificationRule)
                .where(NotificationRule.name == "No commit")
            )
            == 0
        )


async def test_notification_confirmation_prevents_write():
    actor = await synthetic_user()
    result = await notification_call(
        "create", actor, notification_values(), confirmed=False
    )
    assert result.get("error") or result.get("requires_confirmation")
    async with AsyncSessionLocal() as s:
        assert (
            await s.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(
                    AuditLog.actor_user_id == actor.id,
                    AuditLog.action == "notification_rule.create",
                )
            )
            == 0
        )


async def test_notification_real_actor_required():
    actor = await synthetic_user(UserRole.STANDARD)
    result = await notification_call("create", actor, notification_values())
    assert result["error"] == "Admin access required"




async def test_notification_concurrent_partial_updates():
    import asyncio

    actor = await synthetic_user()
    async with AsyncSessionLocal() as s:
        row = await notification_rules.create_rule(
            s, notification_values(), user=actor, source="api"
        )

    async def edit(changes):
        async with AsyncSessionLocal() as s:
            await notification_rules.update_rule(s, row.id, changes, user=actor, source="api")

    await asyncio.gather(edit({"name": "Both survive"}), edit({"is_active": True}))
    async with AsyncSessionLocal() as s:
        persisted = await s.get(NotificationRule, row.id)
        assert persisted.name == "Both survive"
        assert persisted.is_active is True


from app.api.v1 import automations as automation_api
from app.models import AutomationRule
from app.services import automations as automation_owner


def automation_values():
    return {
        "name": " Synthetic Automation ",
        "description": "original",
        "triggers": [
            {"type": "webhook.received", "config": {"webhook_key": "synthetic-" + uuid.uuid4().hex}}
        ],
        "conditions": [],
        "actions": [{"type": "maintenance_mode.disable", "config": {}}],
        "is_active": False,
    }


@pytest_asyncio.fixture(autouse=True)
async def automation_preview(monkeypatch):
    async def preview(*args, **kw):
        return {"synthetic": True}

    monkeypatch.setattr(automation_owner.AutomationService, "dry_run_rule", preview)


async def automation_call(action, actor, data=None, row_id=None, confirmed=True):
    data = dict(data or {})
    app = FastAPI()
    app.include_router(automation_api.router, prefix="/api/v1/automations")
    app.dependency_overrides[current_user] = lambda: actor
    if confirmed:
        payload = {**data, "rule_id": str(row_id)} if row_id else data
        async with AsyncSessionLocal() as s:
            c = await action_confirmations.create_action_confirmation(
                s, user=actor, action="automation_rule." + action, payload=payload
            )
        data["confirmation_token"] = c["confirmation_token"]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://synthetic"
    ) as client:
        response = await client.request(
            {"create": "POST", "update": "PATCH", "delete": "DELETE"}[action],
            "/api/v1/automations/rules" + (f"/{row_id}" if row_id else ""),
            json=data,
        )
    if response.status_code >= 400:
        return {"error": response.json()["detail"]}
    return {"automation": response.json() if response.content else None}


async def test_automation_crud_audit_and_action_only_hardening():
    actor = await synthetic_user()
    created = await automation_call("create", actor, automation_values())
    row = created["automation"]
    assert row["name"] == "Synthetic Automation"
    assert row["triggers"][0]["config"]["require_hmac"] is False
    updated = await automation_call(
        "update", actor, {"actions": [{"type": "gate.open", "config": {}}]}, row["id"]
    )
    assert updated["automation"]["triggers"][0]["config"]["require_hmac"] is True
    async with AsyncSessionLocal() as s:
        persisted = await s.get(AutomationRule, uuid.UUID(row["id"]))
        assert persisted.triggers[0]["config"]["require_hmac"] is True
    await automation_call("delete", actor, row_id=row["id"])
    async with AsyncSessionLocal() as s:
        assert await s.get(AutomationRule, uuid.UUID(row["id"])) is None
        rows = (
            await s.scalars(
                select(AuditLog)
                .where(
                    AuditLog.actor_user_id == actor.id, AuditLog.action.like("automation_rule.%")
                )
                .order_by(AuditLog.timestamp)
            )
        ).all()
    assert [x.action for x in rows] == [
        "automation_rule.create",
        "automation_rule.update",
        "automation_rule.delete",
    ]
    assert all(x.actor == actor_from_user(actor) for x in rows)


@pytest.mark.parametrize(
    "changes", [{"name": "   "}, {"name": "x" * 161}, {"actions": []}, {"triggers": []}]
)
async def test_automation_invalid_updates_roll_back(changes):
    actor = await synthetic_user()
    row = (await automation_call("create", actor, automation_values()))["automation"]
    result = await automation_call("update", actor, changes, row["id"])
    assert "error" in result
    async with AsyncSessionLocal() as s:
        persisted = await s.get(AutomationRule, uuid.UUID(row["id"]))
        assert persisted.name == row["name"]
        assert persisted.actions == row["actions"]


@pytest.mark.parametrize("action", ["create", "update", "delete"])
async def test_automation_audit_failure_rolls_back(action, monkeypatch):
    actor = await synthetic_user()
    values_ = automation_values()
    from app.services import automation_rules
    async with AsyncSessionLocal() as s:
        row = await automation_rules.create_rule(s, **values_, created_by=actor)
        await s.commit()

    async def fail(*args, **kw):
        raise RuntimeError("synthetic audit failure")

    monkeypatch.setattr(automation_rules, "write_audit_log", fail)
    with pytest.raises(RuntimeError):
        async with AsyncSessionLocal() as s:
            if action == "create":
                await automation_rules.create_rule(s, **{**values_, "name": "No commit"}, created_by=actor)
            else:
                current = await s.get(AutomationRule, row.id)
                if action == "update":
                    await automation_rules.update_rule(s, current, actor=actor, name="No commit")
                else:
                    await automation_rules.delete_rule(s, current, actor=actor)
            await s.commit()
    async with AsyncSessionLocal() as s:
        persisted = await s.get(AutomationRule, row.id)
        assert persisted.name == row.name
        assert (
            await s.scalar(
                select(func.count())
                .select_from(AutomationRule)
                .where(AutomationRule.name == "No commit")
            )
            == 0
        )


async def test_automation_confirmation_prevents_mutation():
    actor = await synthetic_user()
    result = await automation_call("create", actor, automation_values(), confirmed=False)
    assert result.get("error") or result.get("requires_confirmation")
    async with AsyncSessionLocal() as s:
        assert (
            await s.scalar(
                select(func.count())
                .select_from(AutomationRule)
                .where(AutomationRule.created_by_user_id == actor.id)
            )
            == 0
        )


async def test_automation_requires_real_admin():
    actor = await synthetic_user(UserRole.STANDARD)
    result = await automation_call("create", actor, automation_values())
    assert "error" in result


async def test_pass_requires_admin():
    actor = await synthetic_user(UserRole.STANDARD)
    result = await call("create", actor, values())
    assert result["error"] == "Admin access required"
    assert await audits(actor) == []


async def test_plate_clear_requires_review_and_committed_pass_never_needs_refresh(monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession

    actor = await synthetic_user()
    original_refresh = AsyncSession.refresh

    async def prevent_postcommit_refresh(self, row, *args, **kwargs):
        if isinstance(row, VisitorPass) and not self.in_transaction():
            raise AssertionError("The response must already be captured")
        return await original_refresh(self, row, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "refresh", prevent_postcommit_refresh)
    identity = (await call("create", actor, values()))["visitor_pass"]["id"]
    refused = await call("update", actor, {"number_plate": None}, identity, reviewed={})
    assert "does not match" in refused["error"]
    assert len(await audits(actor)) == 1
    approved = await call("update", actor, {"number_plate": None}, identity)
    assert approved["visitor_pass"]["number_plate"] is None

    async def offline(*args, **kwargs):
        raise RuntimeError("Synthetic offline")

    monkeypatch.setattr(owner.event_bus, "publish", offline)
    assert await call("delete", actor, row_id=identity) == {"visitor_pass": None}
    assert [a.action for a in await audits(actor)][-1] == "visitor_pass.delete"


@pytest.mark.parametrize("kind", ["notification", "automation"])
async def test_rule_confirmation_only_applies_to_the_selected_rule(kind):
    actor = await synthetic_user()
    if kind == "notification":
        row = (await notification_call("create", actor, notification_values()))["workflow"]
        api_owner = notification_api
    else:
        row = (await automation_call("create", actor, automation_values()))["automation"]
        api_owner = automation_api
    data = {"name": "Different target"}
    async with AsyncSessionLocal() as s:
        token = await action_confirmations.create_action_confirmation(
            s, user=actor, action=kind+"_rule.update", payload={**data, "rule_id": str(uuid.uuid4())}
        )
    app = FastAPI()
    app.include_router(api_owner.router)
    app.dependency_overrides[current_user] = lambda: actor
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://synthetic") as client:
        response = await client.patch("/rules/" + row["id"], json={**data, "confirmation_token": token["confirmation_token"]})
        assert response.status_code == 403
