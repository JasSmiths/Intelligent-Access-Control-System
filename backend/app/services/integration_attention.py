"""Persist changes in local, configured connections. Never consume remote log replay."""
from __future__ import annotations

import uuid

from sqlalchemy import func, select

from app.db.session import AsyncSessionLocal
from app.models import Anomaly
from app.models.enums import AnomalyType
from app.modules.notifications.base import NotificationContext
from app.services.attention import Problem, commit_with_alerts, report_problem, resolve_problem
from app.services.event_bus import RealtimeEvent
from app.services.notification_runs import NotificationRunStore
from app.services.workflows.catalog import INTEGRATION_DEGRADED_EVENT_TYPE

STATUS_EVENTS = frozenset({"home_assistant.status", "protect.connection.changed", "access_device.status"})


def connection_state(event: RealtimeEvent) -> tuple[str, str, bool] | None:
    status = event.payload
    if event.type == "access_device.status":
        reason = status.get("reason")
        if reason not in {"esphome.connected", "esphome.disconnected", "esphome.stream_failed"}:
            return None
        stream = status["status"]["state_stream_status"].get("esphome", {})
        connected = reason == "esphome.connected" and stream.get("connected") is True
        return "esphome", "ESPHome", connected and all(
            device.get("connected") for device in stream.get("devices", [])
        )
    if status.get("configured") is not True:
        return None
    if event.type == "home_assistant.status" and (status.get("degraded") or status.get("connected")):
        return "home_assistant", "Home Assistant", not status.get("degraded")
    if event.type == "protect.connection.changed":
        if status.get("connected") is False or any(
            state in {"disconnected", "auth_failed"} for state in status.get("websocket_states", {}).values()
        ):
            return "protect", "UniFi Protect", False
        if status.get("realtime_connected") is True:
            return "protect", "UniFi Protect", True
    return None  # Starting, unconfigured or incomplete evidence.


async def record_connection_status(event: RealtimeEvent) -> None:
    observation = connection_state(event)
    if observation is None:
        return
    key, name, healthy = observation
    async with AsyncSessionLocal() as session:
        await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"iacs:connection:{key}"))))
        opened = await session.scalar(select(Anomaly).where(
            Anomaly.anomaly_type == AnomalyType.OPERATIONAL,
            Anomaly.resolved_at.is_(None),
            Anomaly.context["component"].astext == key,
        ).order_by(Anomaly.created_at.desc()).limit(1))
        if opened and healthy:
            await resolve_problem(session, Problem.INTEGRATION, uuid.UUID((opened.context or {})["origin_id"]),
                                  f"{name} reconnected.")
        elif not opened and not healthy:
            message = f"{name} lost its connection."
            # Give templates a safe reason. Never retain raw provider errors.
            context = NotificationContext(INTEGRATION_DEGRADED_EVENT_TYPE, f"{name} degraded", "warning", {
                "integration_name": name, "integration_status": "Degraded", "integration_reason": message,
                "integration_last_connected_at": event.payload.get("last_connected_at") or "",
                "integration_last_failure_at": event.created_at, "message": message,
                "occurred_at": event.created_at, "source": key,
            })
            await report_problem(session, Problem.INTEGRATION, uuid.uuid4(), message, component=key,
                                 queue=NotificationRunStore(), specific=context)
        else:
            return
        await commit_with_alerts(session)
