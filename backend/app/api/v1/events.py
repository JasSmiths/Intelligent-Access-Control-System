import hashlib
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import Date, String, case, cast, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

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
from app.services.access.event_reads import public_event_payload, public_event_query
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
from app.services.attention import ALERT_CONTEXT_PLATE, PLATE_ADMITTED, PLATE_DENIED, alert_message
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
    filters = {
        "q": (q or "").strip(),
        "from": start,
        "to": end,
        "direction": direction,
        "decision": decision, "category": category,
    }
    as_of, after_stamp, after_id = read_cursor(cursor, filters)
    query = public_event_query().where(AccessEvent.created_at <= as_of)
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
    if filters["q"]:
        pattern = f"%{filters['q']}%"
        query = query.where(
            or_(AccessEvent.registration_number.ilike(pattern), AccessEvent.source.ilike(pattern))
        )
    if after_stamp and after_id:
        query = query.where(
            older_than(AccessEvent.occurred_at, AccessEvent.id, after_stamp, after_id)
        )
    rows = (await session.execute(
        query.order_by(AccessEvent.occurred_at.desc(), AccessEvent.id.desc()).limit(limit + 1)
    )).mappings().all()
    page_rows = rows[:limit]
    next_cursor = (
        write_cursor(as_of, page_rows[-1]["occurred_at"], page_rows[-1]["id"], filters)
        if len(rows) > limit
        else None
    )
    return HistoryPage(
        items=[dict(public_event_payload(row)) for row in page_rows],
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


_ALERT_EVENT = selectinload(Anomaly.event).load_only(
    AccessEvent.id, AccessEvent.registration_number, AccessEvent.snapshot_content_type,
    AccessEvent.snapshot_path, AccessEvent.snapshot_captured_at, AccessEvent.snapshot_bytes,
    AccessEvent.snapshot_width, AccessEvent.snapshot_height, AccessEvent.snapshot_camera,
)
_ALERT_RESOLVER = selectinload(Anomaly.resolved_by).load_only(User.id, User.username, User.full_name)


def _alert_member_hash(ids: list[uuid.UUID]) -> str:
    return hashlib.sha256(",".join(sorted(str(item) for item in ids)).encode()).hexdigest()


def _group_identity(group_id: str) -> tuple[str, str]:
    parts = group_id.split(":", 3)
    if len(parts) != 4 or parts[:2] != ["group", "unauthorized_plate"] or not parts[2]:
        raise HTTPException(status_code=422, detail="Invalid alert group target.")
    return parts[3], parts[2]


async def _group_rows(
    session: AsyncSession, group_id: str, as_of: datetime, timezone: ZoneInfo, *, lock: bool = False
) -> list[Anomaly]:
    registration, local_date = _group_identity(group_id)
    try:
        day = datetime.fromisoformat(local_date).date()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid alert group date.") from exc
    start = datetime.combine(day, datetime.min.time(), tzinfo=timezone).astimezone(UTC)
    end = datetime.combine(
        day.fromordinal(day.toordinal() + 1), datetime.min.time(), tzinfo=timezone
    ).astimezone(UTC)
    query = (
        select(Anomaly)
        .options(_ALERT_EVENT)
        .outerjoin(Anomaly.event)
        .where(
            func.coalesce(ALERT_CONTEXT_PLATE, AccessEvent.registration_number, "") == registration,
            Anomaly.anomaly_type == AnomalyType.UNAUTHORIZED_PLATE,
            Anomaly.resolved_at.is_(None),
            Anomaly.created_at >= start,
            Anomaly.created_at < end,
            Anomaly.created_at <= as_of,
        )
        .order_by(Anomaly.id)
    )
    if lock:
        query = query.with_for_update(of=Anomaly)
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
    rows = await _group_rows(session, request.group_id, request.as_of, timezone)
    ids = [row.id for row in rows]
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
async def list_events(limit: Annotated[int, Query(ge=1, le=250)] = 50) -> list[dict]:
    async with AsyncSessionLocal() as session:
        rows = (await session.execute(
            public_event_query().order_by(AccessEvent.occurred_at.desc(), AccessEvent.id.desc())
            .limit(limit)
        )).mappings().all()
    return [dict(public_event_payload(row)) for row in rows]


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
):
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


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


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
    fetch_limit = min(limit * 5, 1000)
    query = select(Anomaly).order_by(Anomaly.created_at.desc(), Anomaly.id.desc()).limit(fetch_limit)
    if status_filter == "open":
        query = query.where(Anomaly.resolved_at.is_(None))
    elif status_filter == "resolved":
        query = query.where(Anomaly.resolved_at.is_not(None))
    if severity:
        query = query.where(Anomaly.severity == severity)
    if type_filter:
        query = query.where(Anomaly.anomaly_type == type_filter)
    if q:
        pattern = f"%{q.strip()}%"
        query = query.outerjoin(Anomaly.event).where(
            or_(Anomaly.message.ilike(pattern),
                func.coalesce(ALERT_CONTEXT_PLATE, AccessEvent.registration_number).ilike(pattern))
        )

    # A busy day of unknown plates must not crowd an older unresolved command
    # out of the dashboard. Both ordered reads are bounded before hydration.
    if status_filter == "open" and not type_filter:
        # Keep the fixed type visible to PostgreSQL on prepared statements.
        priority = query.where(Anomaly.anomaly_type == literal(
            AnomalyType.OPERATIONAL.name, literal_execute=True,
        )).limit(limit)
        query = select(Anomaly).from_statement(query.union_all(priority))
    rows = (await session.scalars(query.options(_ALERT_EVENT, _ALERT_RESOLVER))).unique().all()
    items = _serialize_alerts(rows, timezone)
    return items[:limit]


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
    filters = {
        "status": status_filter,
        "severity": severity,
        "type": type_filter,
        "q": (q or "").strip().lower(),
        "from": start,
        "to": end,
    }
    as_of, after_stamp, after_id = read_cursor(cursor, filters)
    plate = func.coalesce(ALERT_CONTEXT_PLATE, AccessEvent.registration_number, "")
    local_day = cast(func.timezone(timezone.key, Anomaly.created_at), Date)
    grouped = (Anomaly.anomaly_type == AnomalyType.UNAUTHORIZED_PLATE) & Anomaly.resolved_at.is_(
        None
    )
    group_key = case(
        (grouped, func.concat("group:unauthorized_plate:", cast(local_day, String), ":", plate)),
        else_=cast(Anomaly.id, String),
    )
    display_severity = case(
        (
            Anomaly.anomaly_type == AnomalyType.UNAUTHORIZED_PLATE,
            literal(AnomalySeverity.WARNING.name),
        ),
        else_=cast(Anomaly.severity, String),
    )
    member_match = None
    if filters["q"]:
        pattern = f"%{filters['q']}%"
        display_message = case(
            (
                (Anomaly.anomaly_type == AnomalyType.UNAUTHORIZED_PLATE) & (Anomaly.message != PLATE_ADMITTED),
                literal(PLATE_DENIED),
            ),
            else_=Anomaly.message,
        )
        member_match = or_(
            plate.ilike(pattern),
            display_message.ilike(pattern),
            Anomaly.message.ilike(pattern),
            cast(Anomaly.anomaly_type, String).ilike(pattern),
        )
    columns = [
        Anomaly.id.label("id"),
        group_key.label("group_key"),
        Anomaly.created_at.label("stamp"),
        display_severity.label("display_severity"),
        func.row_number()
        .over(partition_by=group_key, order_by=(Anomaly.created_at.desc(), Anomaly.id.desc()))
        .label("rank"),
    ]
    if member_match is not None:
        columns.append(func.bool_or(member_match).over(partition_by=group_key).label("matches"))
    query = (
        select(*columns)
        .outerjoin(AccessEvent, Anomaly.event_id == AccessEvent.id)
        .where(Anomaly.created_at <= as_of)
    )
    if status_filter == "open":
        query = query.where(Anomaly.resolved_at.is_(None))
    elif status_filter == "resolved":
        query = query.where(Anomaly.resolved_at.is_not(None))
    if type_filter:
        query = query.where(Anomaly.anomaly_type == type_filter)
    ranked = query.subquery()
    summary = select(ranked.c.id, ranked.c.group_key, ranked.c.stamp).where(ranked.c.rank == 1)
    if severity:
        summary = summary.where(ranked.c.display_severity == severity.name)
    if member_match is not None:
        summary = summary.where(ranked.c.matches.is_(True))
    if start:
        summary = summary.where(ranked.c.stamp >= start)
    if end:
        summary = summary.where(ranked.c.stamp < end)
    if after_stamp and after_id:
        summary = summary.where(older_than(ranked.c.stamp, ranked.c.id, after_stamp, after_id))
    page_keys = (
        await session.execute(
            summary.order_by(ranked.c.stamp.desc(), ranked.c.id.desc()).limit(limit + 1)
        )
    ).all()
    selected = page_keys[:limit]
    if not selected:
        return HistoryPage(items=[], next_cursor=None, as_of=as_of)
    selected_keys = [item.group_key for item in selected]
    member_query = (
        select(Anomaly)
        .outerjoin(AccessEvent, Anomaly.event_id == AccessEvent.id)
        .options(_ALERT_EVENT, _ALERT_RESOLVER)
        .where(Anomaly.created_at <= as_of, group_key.in_(selected_keys))
    )
    if status_filter == "open":
        member_query = member_query.where(Anomaly.resolved_at.is_(None))
    elif status_filter == "resolved":
        member_query = member_query.where(Anomaly.resolved_at.is_not(None))
    if type_filter:
        member_query = member_query.where(Anomaly.anomaly_type == type_filter)
    rows = (
        await session.scalars(member_query.order_by(Anomaly.created_at.desc(), Anomaly.id.desc()))
    ).all()
    payload_by_key = {item["id"]: item for item in _serialize_alerts(rows, timezone)}
    try:
        page_items = [payload_by_key[item.group_key] for item in selected]
    except KeyError as exc:
        raise HTTPException(
            status_code=409, detail="Alert history changed during this read. Refresh the page."
        ) from exc
    next_cursor = None
    if len(page_keys) > limit:
        last = selected[-1]
        next_cursor = write_cursor(as_of, last.stamp, last.id, filters)
    return HistoryPage(items=page_items, next_cursor=next_cursor, as_of=as_of)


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
            .options(_ALERT_EVENT, _ALERT_RESOLVER)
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
            or _alert_registration_number(row) != registration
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
        .options(_ALERT_EVENT, _ALERT_RESOLVER)
        .where(Anomaly.id == alert_id)
    )
    if not row:
        raise HTTPException(status_code=404, detail="Alert was not found.")
    if _should_group_unknown_plate(row):
        timezone = site_zone((await get_runtime_config()).site_timezone)
        group_id = f"group:unauthorized_plate:{row.created_at.astimezone(timezone).date().isoformat()}:{_alert_registration_number(row)}"
        as_of = datetime.now(UTC)
        rows = await _group_rows(session, group_id, as_of, timezone)
        if not rows:
            raise HTTPException(
                status_code=409, detail="Alert changed during this read. Refresh the page."
            )
        return {**_serialize_alerts(rows, timezone)[0], "as_of": as_of.isoformat()}
    return _serialize_alert(row)


def _serialize_alerts(rows: list[Anomaly], timezone: ZoneInfo) -> list[dict]:
    groups: dict[tuple[str, str], list[Anomaly]] = {}
    items: list[dict] = []
    for row in rows:
        if _should_group_unknown_plate(row):
            registration = _alert_registration_number(row)
            local_date = row.created_at.astimezone(timezone).date().isoformat()
            groups.setdefault((registration, local_date), []).append(row)
        else:
            items.append(_serialize_alert(row))

    for (registration, local_date), group_rows in groups.items():
        ordered = sorted(group_rows, key=lambda item: (item.created_at, item.id))
        first_seen = ordered[0].created_at
        last_seen = ordered[-1].created_at
        count = len(ordered)
        snapshot = _latest_alert_snapshot(ordered)
        outcomes = {alert_message(row) for row in ordered}
        description = next(iter(outcomes)) if len(outcomes) == 1 else "Unauthorised Plate, Both Denied and Admitted Externally"
        items.append(
            {
                "id": f"group:unauthorized_plate:{local_date}:{registration}",
                "alert_ids": [str(item.id) for item in ordered],
                "member_hash": _alert_member_hash([item.id for item in ordered]),
                "grouped": True,
                "type": AnomalyType.UNAUTHORIZED_PLATE.value,
                "severity": AnomalySeverity.WARNING.value,
                "status": "open",
                "message": description,
                "registration_number": registration,
                "event_id": str(ordered[-1].event_id) if ordered[-1].event_id else None,
                "count": count,
                "local_date": local_date,
                "created_at": last_seen.isoformat(),
                "first_seen_at": first_seen.isoformat(),
                "last_seen_at": last_seen.isoformat(),
                "resolved_at": None,
                "resolved_by_user_id": None,
                "resolved_by": None,
                "resolution_note": None,
                "snapshot_url": snapshot.get("url") if snapshot else None,
                "snapshot_captured_at": snapshot.get("captured_at") if snapshot else None,
                "snapshot_bytes": snapshot.get("bytes") if snapshot else None,
            }
        )

    return sorted(items, key=lambda item: (
        item["status"] == "open" and item["type"] == AnomalyType.OPERATIONAL.value,
        item["last_seen_at"] or item["created_at"], item["id"],
    ), reverse=True)


def _serialize_alert(row: Anomaly) -> dict:
    return {
        "id": str(row.id),
        "alert_ids": [str(row.id)],
        "member_hash": None,
        "grouped": False,
        "event_id": str(row.event_id) if row.event_id else None,
        "type": row.anomaly_type.value,
        "severity": _alert_display_severity(row).value,
        "status": "resolved" if row.resolved_at else "open",
        "message": alert_message(row),
        "registration_number": _alert_registration_number(row),
        "count": 1,
        "local_date": None,
        "created_at": row.created_at.isoformat(),
        "first_seen_at": row.created_at.isoformat(),
        "last_seen_at": row.created_at.isoformat(),
        "resolved_at": row.resolved_at.isoformat() if row.resolved_at else None,
        "resolved_by_user_id": str(row.resolved_by_user_id) if row.resolved_by_user_id else None,
        "resolved_by": _alert_resolver(row),
        "resolution_note": row.resolution_note,
        "snapshot_url": _alert_snapshot_value(row, "url"),
        "snapshot_captured_at": _alert_snapshot_value(row, "captured_at"),
        "snapshot_bytes": _alert_snapshot_value(row, "bytes"),
    }


def _should_group_unknown_plate(row: Anomaly) -> bool:
    return row.resolved_at is None and row.anomaly_type == AnomalyType.UNAUTHORIZED_PLATE


def _alert_display_severity(row: Anomaly) -> AnomalySeverity:
    if row.anomaly_type == AnomalyType.UNAUTHORIZED_PLATE:
        return AnomalySeverity.WARNING
    return row.severity


def _alert_registration_number(row: Anomaly) -> str:
    context = row.context or {}
    value = context.get("registration_number")
    if isinstance(value, str) and value:
        return value
    if row.event:
        return row.event.registration_number
    return ""


def _alert_resolver(row: Anomaly) -> dict | None:
    user = row.resolved_by
    if not user:
        return None
    return {
        "id": str(user.id),
        "username": user.username,
        "display_name": user.full_name or user.username,
    }


def _latest_alert_snapshot(rows: list[Anomaly]) -> dict | None:
    for row in reversed(rows):
        snapshot = alert_snapshot_metadata(row)
        if snapshot:
            return snapshot
    return None


def _alert_snapshot_value(row: Anomaly, key: str) -> str | int | None:
    snapshot = alert_snapshot_metadata(row)
    value = snapshot.get(key) if snapshot else None
    return value if isinstance(value, (str, int)) else None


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
