"""Bounded reads of incidents and daily unknown-plate groups.

A list or deep link needs one representative per group. Only explicit resolution
loads the complete membership. The digest covers the same ordered UUIDs.
"""

import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import Date, String, case, cast, func, literal, select, true
from sqlalchemy.dialects.postgresql import aggregate_order_by, array, array_agg
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, contains_eager, joinedload
from sqlalchemy.sql import ColumnElement, Select

from app.models import AccessEvent, Anomaly, User
from app.models.enums import AnomalySeverity, AnomalyType
from app.services.access.plate_matching import history_match
from app.services.attention import (
    ALERT_CONTEXT_PLATE,
    PLATE_ADMITTED,
    PLATE_DENIED,
    Problem,
    alert_message,
)
from app.services.snapshots import alert_snapshot_metadata

GROUP_PREFIX = "group:unauthorized_plate:"
PLATE = func.coalesce(ALERT_CONTEXT_PLATE, AccessEvent.registration_number, "")
UNKNOWN_PLATE = Anomaly.anomaly_type == AnomalyType.UNAUTHORIZED_PLATE
GROUPED = UNKNOWN_PLATE & Anomaly.resolved_at.is_(None)
ORDER = (Anomaly.created_at.desc(), Anomaly.id.desc())
_EVENT_COLUMNS = (
    AccessEvent.id, AccessEvent.registration_number, AccessEvent.snapshot_content_type,
    AccessEvent.snapshot_path, AccessEvent.snapshot_captured_at, AccessEvent.snapshot_bytes,
    AccessEvent.snapshot_width, AccessEvent.snapshot_height, AccessEvent.snapshot_camera,
)
_RESOLVER_COLUMNS = (User.id, User.username, User.full_name)
ALERT_EVENT = joinedload(Anomaly.event).load_only(*_EVENT_COLUMNS)
ALERT_RESOLVER = joinedload(Anomaly.resolved_by).load_only(*_RESOLVER_COLUMNS)


def group_key(zone: ZoneInfo) -> ColumnElement[str]:
    day = cast(func.timezone(zone.key, Anomaly.created_at), Date)
    return case((GROUPED, func.concat(GROUP_PREFIX, cast(day, String), ":", PLATE)), else_=cast(Anomaly.id, String))


def alert_keys(
    zone: ZoneInfo, as_of: datetime, *, status: Literal["open", "resolved", "all"],
    severity: AnomalySeverity | None, kind: AnomalyType | None, text: str,
    dashboard_limit: int | None = None,
) -> Select[Any]:
    key = group_key(zone)
    query = (select(Anomaly.id.label("id"), key.label("group_key"), Anomaly.created_at.label("stamp"))
             .outerjoin(Anomaly.event).where(Anomaly.created_at <= as_of))
    if text:
        displayed = case((UNKNOWN_PLATE & (Anomaly.message != PLATE_ADMITTED), PLATE_DENIED), else_=Anomaly.message)
        matches = history_match(text, PLATE, displayed, Anomaly.message, cast(Anomaly.anomaly_type, String))
        if dashboard_limit is None:
            query = query.add_columns(func.bool_or(matches).over(partition_by=key).label("matches"))
        else:
            query = query.where(matches)
    if status == "open":
        query = query.where(Anomaly.resolved_at.is_(None))
    elif status == "resolved":
        query = query.where(Anomaly.resolved_at.is_not(None))
    if kind:
        query = query.where(Anomaly.anomaly_type == kind)
    if severity:
        displayed_severity = case((UNKNOWN_PLATE, AnomalySeverity.WARNING.name), else_=cast(Anomaly.severity, String))
        query = query.where(displayed_severity == severity.name)
    if dashboard_limit is not None:
        # Keep both ordered index seeks below the dashboard cap. A busy camera
        # must not displace an older unresolved operational issue.
        priority = Anomaly.anomaly_type == literal(AnomalyType.OPERATIONAL.name, literal_execute=True)
        recent = query.add_columns((priority & Anomaly.resolved_at.is_(None)).label("priority")).order_by(*ORDER)
        recent = recent.limit(min(dashboard_limit * 5, 1000))
        if status == "open" and not kind:
            candidates = recent.union_all(recent.where(priority).limit(dashboard_limit)).subquery()
        else:
            candidates = recent.subquery()
        return select(candidates).order_by(candidates.c.priority.desc(), candidates.c.stamp.desc(), candidates.c.id.desc())
    ranked = query.add_columns(func.row_number().over(partition_by=key, order_by=ORDER).label("rank")).subquery()
    page = select(ranked.c.id, ranked.c.group_key, ranked.c.stamp).where(ranked.c.rank == 1)
    return page.where(ranked.c.matches) if text else page


def _group_scope(keys: list[str], zone: ZoneInfo, cutoff: datetime) -> tuple[ColumnElement[bool], ...]:
    days = [date.fromisoformat(key.split(":", 3)[2]) for key in keys]
    start = datetime.combine(min(days), time.min, zone).astimezone(UTC)
    end = datetime.combine(max(days) + timedelta(days=1), time.min, zone).astimezone(UTC)
    return (GROUPED, Anomaly.created_at >= start, Anomaly.created_at < end,
            Anomaly.created_at <= cutoff, group_key(zone).in_(keys))


def _snapshot_fields(snapshot: dict[str, Any] | None) -> dict[str, Any]:
    return {"snapshot_" + field: (snapshot or {}).get(field) for field in ("url", "captured_at", "bytes")}


async def _group_snapshots(
    session: AsyncSession, groups: dict[str, dict[str, Any]], zone: ZoneInfo, cutoff: datetime,
) -> None:
    # File retention can remove the newest image. Stream only snapshot candidates
    # in small batches, newest per group first, and stop once each has an image.
    pending = set(groups)
    key = group_key(zone)
    query = (select(Anomaly, key).outerjoin(Anomaly.event)
             .options(contains_eager(Anomaly.event).load_only(*_EVENT_COLUMNS))
             .where(*_group_scope(list(pending), zone, cutoff), Anomaly.context["snapshot"]["url"].astext.is_not(None))
             .order_by(func.row_number().over(partition_by=key, order_by=ORDER))
             .execution_options(yield_per=64))
    stream = await session.stream(query)
    try:
        async for row, identity in stream:
            if identity in pending and (snapshot := alert_snapshot_metadata(row)):
                groups[identity].update(_snapshot_fields(snapshot))
                pending.remove(identity)
                if not pending:
                    break
    finally:
        await stream.close()


async def _group_summaries(
    session: AsyncSession, keys: list[str], zone: ZoneInfo, cutoff: datetime,
) -> dict[str, dict[str, Any]]:
    key = group_key(zone)
    ids = func.string_agg(cast(Anomaly.id, String), aggregate_order_by(literal(","), Anomaly.id))
    digest = func.encode(func.sha256(func.convert_to(ids, "UTF8")), "hex")
    query = (select(
        key.label("identity"), func.min(Anomaly.created_at).label("first_seen"),
        func.max(Anomaly.created_at).label("last_seen"), func.count().label("size"),
        array_agg(aggregate_order_by(Anomaly.id, *ORDER))[1].label("latest_id"),
        array_agg(aggregate_order_by(Anomaly.event_id, *ORDER))[1].label("event_id"),
        digest.label("member_hash"), func.bool_or(Anomaly.message == PLATE_ADMITTED).label("admitted"),
        func.bool_or(Anomaly.message != PLATE_ADMITTED).label("denied"),
        func.bool_or(Anomaly.context["snapshot"]["url"].astext.is_not(None)).label("has_image"),
    ).outerjoin(Anomaly.event).where(*_group_scope(keys, zone, cutoff)).group_by(key))
    groups: dict[str, dict[str, Any]] = {}
    images: dict[str, dict[str, Any]] = {}
    for row in await session.execute(query):
        _, _, day, registration = row.identity.split(":", 3)
        message = PLATE_ADMITTED if row.admitted else PLATE_DENIED
        if row.admitted and row.denied:
            message = "Unauthorised Plate, Both Denied and Admitted Externally"
        groups[row.identity] = {
            "id": row.identity, "representative_id": str(row.latest_id),
            "member_hash": row.member_hash, "grouped": True,
            "type": AnomalyType.UNAUTHORIZED_PLATE.value, "severity": AnomalySeverity.WARNING.value,
            "status": "open", "message": message, "registration_number": registration,
            "event_id": str(row.event_id) if row.event_id else None,
            "count": row.size, "local_date": day, "created_at": row.last_seen.isoformat(),
            "first_seen_at": row.first_seen.isoformat(), "last_seen_at": row.last_seen.isoformat(),
            "resolved_at": None, "resolved_by_user_id": None, "resolved_by": None,
            "resolution_note": None, **_snapshot_fields(None),
        }
        if row.has_image:
            images[row.identity] = groups[row.identity]
    if images:
        await _group_snapshots(session, images, zone, cutoff)
    return groups


def _individual_alerts(ids: list[uuid.UUID]) -> Select[tuple[Anomaly]]:
    # One bounded join for the selected keys. An IN list can instead make
    # PostgreSQL scan both complete histories for an ordinary dashboard page.
    keys = select(func.unnest(array(ids)).label("id")).subquery()
    hit = (select(Anomaly, *_EVENT_COLUMNS).outerjoin(Anomaly.event)
           .where(Anomaly.id == keys.c.id, ~GROUPED).correlate(keys).limit(1).lateral())
    alert = aliased(Anomaly, hit)
    return select(alert).select_from(keys).join(hit, true()).options(
        contains_eager(alert.event, alias=hit).load_only(*_EVENT_COLUMNS),
        joinedload(alert.resolved_by).load_only(*_RESOLVER_COLUMNS),
    )


async def alert_summaries(
    session: AsyncSession, keys: list[str], zone: ZoneInfo, cutoff: datetime, *, admin: bool,
) -> dict[str, dict[str, Any]]:
    grouped = [key for key in keys if key.startswith(GROUP_PREFIX)]
    items = await _group_summaries(session, grouped, zone, cutoff) if grouped else {}
    singles = [uuid.UUID(key) for key in keys if not key.startswith(GROUP_PREFIX)]
    if singles:
        rows = await session.scalars(_individual_alerts(singles))
        for row in rows:
            items[str(row.id)] = serialize_alert(row, admin=admin)
    return items


def serialize_alert(row: Anomaly, *, admin: bool) -> dict[str, Any]:
    operational = row.anomaly_type == AnomalyType.OPERATIONAL
    receipt = None
    if admin and operational and isinstance(row.context, dict) and row.context.get("problem") == Problem.NOTIFICATION:
        try:
            origin = uuid.UUID(str(row.context.get("origin_id")))
        except ValueError:
            pass
        else:
            if Problem.NOTIFICATION.identity(origin) == row.id:
                receipt = str(origin)
    return {
        **({"notification_run_id": receipt} if receipt else {}),
        "id": str(row.id),
        "member_hash": None,
        "grouped": False,
        "event_id": str(row.event_id) if row.event_id else None,
        "type": row.anomaly_type.value,
        "severity": _alert_display_severity(row).value,
        "status": "resolved" if row.resolved_at else "open",
        "message": alert_message(row),
        "registration_number": alert_registration_number(row),
        "count": 1,
        "local_date": None,
        "created_at": row.created_at.isoformat(),
        "first_seen_at": row.created_at.isoformat(),
        "last_seen_at": row.created_at.isoformat(),
        "resolved_at": row.resolved_at.isoformat() if row.resolved_at else None,
        "resolved_by_user_id": str(row.resolved_by_user_id) if row.resolved_by_user_id else None,
        "resolved_by": _alert_resolver(row),
        "resolution_note": row.resolution_note if admin or not operational else None,
        **_snapshot_fields(alert_snapshot_metadata(row)),
    }


def _alert_display_severity(row: Anomaly) -> AnomalySeverity:
    if row.anomaly_type == AnomalyType.UNAUTHORIZED_PLATE:
        return AnomalySeverity.WARNING
    return row.severity


def alert_registration_number(row: Anomaly) -> str:
    context = row.context or {}
    value = context.get("registration_number")
    if isinstance(value, str) and value:
        return value
    if row.event:
        return row.event.registration_number
    return ""


def _alert_resolver(row: Anomaly) -> dict[str, Any] | None:
    user = row.resolved_by
    if not user:
        return None
    return {
        "id": str(user.id),
        "username": user.username,
        "display_name": user.full_name or user.username,
    }
