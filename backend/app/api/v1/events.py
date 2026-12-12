import hashlib
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import admin_user, current_user
from app.api.v1.history import (
    HistoryPage,
    older_than,
    range_boundary,
    read_cursor,
    site_zone,
    write_cursor,
)
from app.core.task_lifecycle import drain_owned
from app.db.session import AsyncSessionLocal, get_db_session
from app.models import AccessEvent, Anomaly, User
from app.models.enums import AccessDecision, AccessDirection, AnomalySeverity, AnomalyType, UserRole
from app.services.access.activity import ActivityDetail, activity_detail
from app.services.access.event_reads import public_event_page, public_event_payload
from app.services.access.plate_matching import history_match
from app.services.access.window_candidates import (
    CandidateEvidenceConflict,
    CandidateEvidencePage,
    event_candidate_page_in_session,
)
from app.services.action_confirmations import (
    ActionConfirmationError,
    consume_action_confirmation,
    create_action_confirmation,
    persist_confirmation_rejection,
)
from app.services.alert_reads import (
    ALERT_EVENT,
    ALERT_RESOLVER,
    GROUP_PREFIX,
    GROUPED,
    PLATE,
    alert_keys,
    alert_registration_number,
    alert_summaries,
    serialize_alert,
)
from app.services.event_bus import event_bus
from app.services.expected_presence import expected_presence_summary_today, expected_presence_today
from app.services.presence_reads import (
    PresenceRow,
    PresenceSummary,
    list_presence_in_session,
    presence_summary_in_session,
)
from app.services.profile_photos import compact_image_bytes
from app.services.settings import get_runtime_config
from app.services.snapshots import (
    alert_snapshot_metadata,
    alert_snapshot_path,
    get_snapshot_manager,
)
from app.services.telemetry import TELEMETRY_CATEGORY_ACCESS, actor_from_user, write_audit_log

router = APIRouter()


@router.get("/events/history", response_model=HistoryPage[dict[str, Any]])
async def events_history(
    _: Annotated[User, Depends(current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: Annotated[int, Query(ge=1, le=250)] = 50,
    cursor: Annotated[str | None, Query(max_length=1024)] = None,
    q: Annotated[str | None, Query(max_length=120)] = None,
    from_: Annotated[str | None, Query(alias="from")] = None,
    to: Annotated[str | None, Query()] = None,
    direction: AccessDirection | None = None,
    decision: AccessDecision | None = None,
    category: Literal["attention"] | None = None,
) -> HistoryPage[dict[str, Any]]:
    zone = site_zone((await get_runtime_config()).site_timezone)
    start, end = range_boundary(from_, zone), range_boundary(to, zone)
    if start and end and start >= end:
        raise HTTPException(status_code=422, detail="History start must be before end.")
    text = (q or "").strip()
    filters = {
        "q": text,
        "from": start,
        "to": end,
        "direction": direction,
        "decision": decision, "category": category,
    }
    as_of, after_stamp, after_id = read_cursor(cursor, filters)
    query = select(AccessEvent.id).where(AccessEvent.created_at <= as_of)
    if start:
        query = query.where(AccessEvent.occurred_at >= start)
    if end:
        query = query.where(AccessEvent.occurred_at < end)
    if category == "attention":
        query = query.where(select(Anomaly.id).where(
            Anomaly.event_id == AccessEvent.id, Anomaly.resolved_at.is_(None),
            Anomaly.anomaly_type == AnomalyType.OPERATIONAL,
        ).exists())
    if direction:
        query = query.where(AccessEvent.direction == direction)
    if decision:
        query = query.where(AccessEvent.decision == decision)
    if text:
        query = query.where(history_match(text, AccessEvent.registration_number, AccessEvent.source))
    if after_stamp and after_id:
        query = query.where(
            older_than(AccessEvent.occurred_at, AccessEvent.id, after_stamp, after_id)
        )
    rows = (await session.execute(public_event_page(query, limit + 1))).mappings().all()
    page_rows = rows[:limit]
    next_cursor = (
        write_cursor(as_of, page_rows[-1]["occurred_at"], page_rows[-1]["id"], filters)
        if len(rows) > limit
        else None
    )
    return HistoryPage(
        cursor=cursor or write_cursor(as_of, None, None, filters),
        items=[dict(public_event_payload(row, admin=_.role == UserRole.ADMIN)) for row in page_rows],
        next_cursor=next_cursor,
        as_of=as_of,
    )


class AlertActionRequest(BaseModel):
    alert_ids: list[uuid.UUID] = Field(default_factory=list, max_length=200)
    action: Literal["resolve", "reopen"]
    note: str | None = Field(default=None, max_length=1000)
    group_id: str | None = Field(default=None, max_length=200)
    confirmation_token: str | None = Field(default=None, max_length=160)


class AlertGroupConfirmationRequest(BaseModel):
    group_id: str = Field(max_length=200)
    as_of: datetime
    member_hash: str = Field(min_length=64, max_length=64)
    count: int = Field(ge=1)
    note: str | None = Field(default=None, max_length=1000)


def _alert_member_hash(ids: list[uuid.UUID]) -> str:
    return hashlib.sha256(",".join(sorted(str(item) for item in ids)).encode()).hexdigest()


def _group_identity(group_id: str) -> tuple[str, str]:
    parts = group_id.split(":", 3)
    if len(parts) != 4 or parts[:2] != ["group", "unauthorized_plate"] or not parts[2]:
        raise HTTPException(status_code=422, detail="Invalid alert group target.")
    return parts[3], parts[2]


async def _group_members(
    session: AsyncSession, group_id: str, as_of: datetime, timezone: ZoneInfo,
) -> list[uuid.UUID]:
    registration, local_date = _group_identity(group_id)
    try:
        day = datetime.fromisoformat(local_date).date()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid alert group date.") from exc
    start = datetime.combine(day, datetime.min.time(), tzinfo=timezone).astimezone(UTC)
    end = datetime.combine(
        day.fromordinal(day.toordinal() + 1), datetime.min.time(), tzinfo=timezone
    ).astimezone(UTC)
    query = (select(Anomaly.id).outerjoin(Anomaly.event)
             .where(GROUPED, PLATE == registration, Anomaly.created_at >= start,
                    Anomaly.created_at < end, Anomaly.created_at <= as_of)
             .order_by(Anomaly.id))
    return list((await session.scalars(query)).all())


@router.post("/alerts/groups/confirmation")
async def confirm_alert_group(
    request: AlertGroupConfirmationRequest,
    actor: Annotated[User, Depends(current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    if request.as_of.tzinfo is None or request.as_of > datetime.now(UTC):
        raise HTTPException(status_code=422, detail="Invalid alert history cutoff.")
    timezone = site_zone((await get_runtime_config()).site_timezone)
    ids = await _group_members(session, request.group_id, request.as_of, timezone)
    if len(ids) != request.count or _alert_member_hash(ids) != request.member_hash:
        raise HTTPException(
            status_code=409, detail="Alert group changed. Refresh and review it again."
        )
    note = request.note.strip() if request.note else None
    payload = {"group_id": request.group_id, "action": "resolve", "note": note}
    confirmation = await create_action_confirmation(
        session,
        user=actor,
        action="alert.group.resolve",
        payload=payload,
        target_entity="AlertGroup",
        target_id=request.group_id,
        target_label=f"{len(ids)} alerts",
        reason="Resolve reviewed alert group",
        metadata={"alert_ids": [str(item) for item in ids], "member_hash": request.member_hash},
    )
    return {
        **confirmation,
        "count": len(ids),
        "member_hash": request.member_hash,
        "as_of": request.as_of.isoformat(),
    }


@router.get("/events")
async def list_events(_: Annotated[User, Depends(current_user)], limit: Annotated[int, Query(ge=1, le=250)] = 50) -> list[dict]:
    async with AsyncSessionLocal() as session:
        rows = (await session.execute(
            public_event_page(select(AccessEvent.id), limit)
        )).mappings().all()
    return [dict(public_event_payload(row, admin=_.role == UserRole.ADMIN)) for row in rows]


@router.get("/events/{event_id}", response_model=ActivityDetail)
async def event_detail(
    event_id: uuid.UUID,
    user: Annotated[User, Depends(current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ActivityDetail:
    detail = await activity_detail(session, event_id, admin=user.role == UserRole.ADMIN)
    if detail is None:
        raise HTTPException(status_code=404, detail="Event was not found.")
    return detail


@router.get("/events/{event_id}/candidates", response_model=CandidateEvidencePage)
async def event_candidates(
    event_id: uuid.UUID,
    _: Annotated[User, Depends(admin_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: Annotated[int, Query(ge=1, le=50)] = 50,
    cursor: Annotated[str | None, Query(max_length=1024)] = None,
) -> CandidateEvidencePage:
    try:
        page = await event_candidate_page_in_session(session, event_id, cursor=cursor, limit=limit)
    except CandidateEvidenceConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if page is None:
        raise HTTPException(status_code=404, detail="Complete candidate evidence is unavailable for this event.")
    return page


@router.get("/events/{event_id}/snapshot", response_model=None)
async def event_snapshot(
    event_id: uuid.UUID,
    _: Annotated[User, Depends(current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    variant: Annotated[Literal["thumb", "full"], Query()] = "full",
) -> Response:
    row = await session.get(AccessEvent, event_id)
    if not row or not row.snapshot_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Event snapshot was not found."
        )
    try:
        path = get_snapshot_manager().resolve_path(row.snapshot_path)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Event snapshot was not found.",
        ) from exc
    if variant == "thumb":
        try:
            content_type, content = compact_image_bytes(
                path.read_bytes(),
                row.snapshot_content_type or "image/jpeg",
                max_edge_px=96,
            )
            return Response(
                content=content,
                media_type=content_type,
                headers={"Cache-Control": "private, no-store"},
            )
        except OSError:
            pass
    return FileResponse(
        path,
        media_type=row.snapshot_content_type or "image/jpeg",
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/presence")
async def list_presence() -> list[PresenceRow]:
    session = AsyncSessionLocal()
    try:
        return await list_presence_in_session(session)
    finally:
        await drain_owned(session.close())


@router.get("/presence/summary")
async def presence_summary(_: Annotated[User, Depends(current_user)]) -> PresenceSummary:
    session = AsyncSessionLocal()
    try:
        zone = site_zone((await get_runtime_config()).site_timezone)
        return await presence_summary_in_session(session, timezone=zone)
    finally:
        await drain_owned(session.close())


@router.get("/presence/expected-today")
async def expected_presence_for_today(
    _: Annotated[User, Depends(current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    config = await get_runtime_config()
    return await expected_presence_today(session, timezone_name=config.site_timezone)


@router.get("/presence/expected-today/summary")
async def expected_presence_summary_for_today(
    _: Annotated[User, Depends(current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    config = await get_runtime_config()
    return await expected_presence_summary_today(session, timezone_name=config.site_timezone)


@router.get("/alerts")
async def list_alerts(
    _: Annotated[User, Depends(current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    status_filter: Annotated[Literal["open", "resolved", "all"], Query(alias="status")] = "open",
    severity: Annotated[AnomalySeverity | None, Query()] = None,
    type_filter: Annotated[AnomalyType | None, Query(alias="type")] = None,
    q: Annotated[str | None, Query(max_length=120)] = None,
    limit: Annotated[int, Query(ge=1, le=250)] = 100,
) -> list[dict]:
    config = await get_runtime_config()
    timezone = site_zone(config.site_timezone)
    cutoff = datetime.now(UTC)
    query = alert_keys(timezone, cutoff, status=status_filter, severity=severity, kind=type_filter,
                       text=(q or "").strip(), dashboard_limit=limit)
    rows = await session.execute(query)
    keys = list(dict.fromkeys(row.group_key for row in rows))[:limit]
    items = await alert_summaries(session, keys, timezone, cutoff, admin=_.role == UserRole.ADMIN)
    return [items[key] for key in keys if key in items]


@router.get("/alerts/history", response_model=HistoryPage[dict[str, Any]])
async def alerts_history(
    _: Annotated[User, Depends(current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    status_filter: Annotated[Literal["open", "resolved", "all"], Query(alias="status")] = "open",
    severity: AnomalySeverity | None = None,
    type_filter: Annotated[AnomalyType | None, Query(alias="type")] = None,
    q: Annotated[str | None, Query(max_length=120)] = None,
    from_: Annotated[str | None, Query(alias="from")] = None,
    to: str | None = None,
    limit: Annotated[int, Query(ge=1, le=250)] = 50,
    cursor: Annotated[str | None, Query(max_length=1024)] = None,
) -> HistoryPage[dict[str, Any]]:
    timezone = site_zone((await get_runtime_config()).site_timezone)
    start, end = range_boundary(from_, timezone), range_boundary(to, timezone)
    if start and end and start >= end:
        raise HTTPException(status_code=422, detail="History start must be before end.")
    text = (q or "").strip().lower()
    filters = {
        "status": status_filter,
        "severity": severity,
        "type": type_filter,
        "q": text,
        "from": start,
        "to": end,
    }
    as_of, after_stamp, after_id = read_cursor(cursor, filters)
    summary = alert_keys(timezone, as_of, status=status_filter, severity=severity, kind=type_filter, text=text)
    ranked = summary.selected_columns
    if start:
        summary = summary.where(ranked.stamp >= start)
    if end:
        summary = summary.where(ranked.stamp < end)
    if after_stamp and after_id:
        summary = summary.where(older_than(ranked.stamp, ranked.id, after_stamp, after_id))
    page_keys = (
        await session.execute(
            summary.order_by(ranked.stamp.desc(), ranked.id.desc()).limit(limit + 1)
        )
    ).all()
    selected = page_keys[:limit]
    payload_by_key = await alert_summaries(
        session, [item.group_key for item in selected], timezone, as_of, admin=_.role == UserRole.ADMIN,
    )
    page_items = []
    for item in selected:
        summary_item = payload_by_key.get(item.group_key)
        if (not summary_item or (status_filter != "all" and summary_item["status"] != status_filter)
                or summary_item.get("representative_id", item.group_key) != str(item.id)):
            raise HTTPException(status_code=409, detail="Alert history changed during this read. Refresh the page.")
        page_items.append(summary_item)
    next_cursor = None
    if len(page_keys) > limit:
        last = selected[-1]
        next_cursor = write_cursor(as_of, last.stamp, last.id, filters)
    return HistoryPage(cursor=cursor or write_cursor(as_of, None, None, filters), items=page_items, next_cursor=next_cursor, as_of=as_of)


@router.patch("/alerts/action")
async def action_alerts(
    request: AlertActionRequest,
    actor: Annotated[User, Depends(current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    if request.group_id:
        if request.alert_ids or request.action != "resolve":
            raise HTTPException(status_code=422, detail="Invalid alert group action.")
        note = request.note.strip() if request.note else None
        try:
            confirmation = await consume_action_confirmation(
                session,
                user=actor,
                action="alert.group.resolve",
                payload={"group_id": request.group_id, "action": "resolve", "note": note},
                confirmation_token=request.confirmation_token,
                commit=False,
            )
        except ActionConfirmationError as exc:
            await session.rollback()
            await persist_confirmation_rejection(exc.rejection)
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        frozen_ids = (confirmation.metadata_ or {}).get("alert_ids")
        if (
            not isinstance(frozen_ids, list)
            or not frozen_ids
            or any(not isinstance(item, str) for item in frozen_ids)
        ):
            await session.rollback()
            raise HTTPException(status_code=409, detail="Alert group confirmation is invalid.")
        alert_ids = [uuid.UUID(item) for item in frozen_ids]
    else:
        alert_ids = list(dict.fromkeys(request.alert_ids))
        if not alert_ids or request.confirmation_token:
            raise HTTPException(status_code=422, detail="Alert IDs are required.")
    rows = (
        await session.scalars(
            select(Anomaly)
            .options(ALERT_EVENT, ALERT_RESOLVER)
            .where(Anomaly.id.in_(alert_ids))
            .order_by(Anomaly.id)
            .with_for_update(of=Anomaly)
        )
    ).all()
    if any(row.anomaly_type == AnomalyType.OPERATIONAL for row in rows) and actor.role != UserRole.ADMIN:
        await session.rollback()
        raise HTTPException(status_code=403, detail="Only an Admin can change an operational alert.")
    if len(rows) != len(alert_ids):
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="One or more alerts were not found."
        )
    if request.group_id:
        registration, local_date = _group_identity(request.group_id)
        timezone = site_zone((await get_runtime_config()).site_timezone)
        if any(
            row.resolved_at is not None
            or row.anomaly_type != AnomalyType.UNAUTHORIZED_PLATE
            or alert_registration_number(row) != registration
            or row.created_at.astimezone(timezone).date().isoformat() != local_date
            for row in rows
        ):
            await session.rollback()
            raise HTTPException(
                status_code=409, detail="Alert group changed. Refresh and review it again."
            )

    before = [_alert_audit_snapshot(row) for row in rows]
    note = request.note.strip() if request.note else None
    now = datetime.now(tz=UTC)
    _apply_alert_action(rows, request.action, actor.id, note, now)

    await session.flush()
    await write_audit_log(
        session,
        category=TELEMETRY_CATEGORY_ACCESS,
        action=f"alert.{request.action}",
        actor=actor_from_user(actor),
        actor_user_id=actor.id,
        target_entity="Alert",
        target_id=str(rows[0].id) if len(rows) == 1 else "bulk",
        target_label=f"{len(rows)} alert{'s' if len(rows) != 1 else ''}",
        diff={"old": before, "new": [_alert_audit_snapshot(row) for row in rows]},
        metadata={"alert_ids": [str(row.id) for row in rows], "note": note},
    )
    await session.commit()
    try:
        await event_bus.publish(
            "alerts.updated",
            {
                "action": request.action,
                "alert_ids": [str(row.id) for row in rows],
                "count": len(rows),
            },
        )
    except Exception:  # noqa: BLE001, S110 - Optional publication cannot undo the committed domain transaction.
        # The audited transaction has committed; a refresh will see its result.
        pass
    return {"updated": len(rows), "alert_ids": [str(row.id) for row in rows]}


@router.get("/alerts/{alert_id}/snapshot")
async def alert_snapshot(
    alert_id: uuid.UUID,
    _: Annotated[User, Depends(current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> FileResponse:
    row = await session.get(Anomaly, alert_id)
    if not row or row.anomaly_type != AnomalyType.UNAUTHORIZED_PLATE:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Alert snapshot was not found."
        )
    metadata = alert_snapshot_metadata(row)
    path = alert_snapshot_path(alert_id)
    if not metadata or not path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Alert snapshot was not found."
        )
    return FileResponse(
        path,
        media_type=str(metadata.get("content_type") or "image/jpeg"),
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/alerts/{alert_id}")
async def alert_detail(
    alert_id: uuid.UUID,
    _: Annotated[User, Depends(current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    row = await session.scalar(
        select(Anomaly)
        .options(ALERT_EVENT, ALERT_RESOLVER)
        .where(Anomaly.id == alert_id)
    )
    if not row:
        raise HTTPException(status_code=404, detail="Alert was not found.")
    admin = _.role == UserRole.ADMIN
    if row.resolved_at is not None or row.anomaly_type != AnomalyType.UNAUTHORIZED_PLATE:
        return serialize_alert(row, admin=admin)
    timezone = site_zone((await get_runtime_config()).site_timezone)
    day = row.created_at.astimezone(timezone).date().isoformat()
    group_id = f"{GROUP_PREFIX}{day}:{alert_registration_number(row)}"
    as_of = datetime.now(UTC)
    items = await alert_summaries(session, [group_id], timezone, as_of, admin=admin)
    if group_id not in items:
        raise HTTPException(status_code=409, detail="Alert changed during this read. Refresh the page.")
    return {**items[group_id], "as_of": as_of.isoformat()}


def _alert_audit_snapshot(row: Anomaly) -> dict:
    return {
        "id": str(row.id),
        "type": row.anomaly_type.value,
        "severity": row.severity.value,
        "status": "resolved" if row.resolved_at else "open",
        "resolved_at": row.resolved_at.isoformat() if row.resolved_at else None,
        "resolved_by_user_id": str(row.resolved_by_user_id) if row.resolved_by_user_id else None,
        "resolution_note": row.resolution_note,
    }


def _apply_alert_action(
    rows: list[Anomaly],
    action: Literal["resolve", "reopen"],
    actor_user_id: uuid.UUID,
    note: str | None,
    resolved_at: datetime,
) -> None:
    for row in rows:
        if action == "resolve":
            row.resolved_at = resolved_at
            row.resolved_by_user_id = actor_user_id
            row.resolution_note = note
        else:
            row.resolved_at = None
            row.resolved_by_user_id = None
            row.resolution_note = None
