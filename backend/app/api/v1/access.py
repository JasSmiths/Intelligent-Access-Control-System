import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, selectinload

from app.api.dependencies import admin_user, current_user
from app.api.v1.history import (
    HistoryPage,
    older_than,
    range_boundary,
    read_cursor,
    site_zone,
    write_cursor,
)
from app.db.session import get_db_session
from app.models import GateCommandRecord, MovementSagaRecord, User
from app.models.enums import (
    GateCommandState,
    MovementSagaState,
    UserRole,
)
from app.services.movement.review import (
    ReviewTarget,
    gate_command_payload,
    movement_payload,
    request_reconciliation,
)
from app.services.mutation_context import MutationError
from app.services.settings import get_runtime_config

router = APIRouter()


class MovementReconciliationRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


@router.get("/movements/history", response_model=HistoryPage[dict[str, Any]])
async def movements_history(
    _: Annotated[User, Depends(current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: Annotated[int, Query(ge=1, le=250)] = 50,
    cursor: Annotated[str | None, Query(max_length=1024)] = None,
    q: Annotated[str | None, Query(max_length=120)] = None,
    from_: Annotated[str | None, Query(alias="from")] = None,
    to: Annotated[str | None, Query()] = None,
    state: MovementSagaState | None = None,
    reconciliation_required: bool | None = None,
    category: Literal[
        "pending", "confirmed", "needs_reconciliation", "failed", "suppressed", "unknown"
    ]
    | None = None,
) -> HistoryPage[dict[str, Any]]:
    zone = site_zone((await get_runtime_config()).site_timezone)
    start, end = range_boundary(from_, zone), range_boundary(to, zone)
    if start and end and start >= end:
        raise HTTPException(status_code=422, detail="History start must be before end.")
    filters = {
        "q": (q or "").strip(),
        "from": start,
        "to": end,
        "state": state,
        "reconciliation_required": reconciliation_required,
        "category": category,
    }
    as_of, after_stamp, after_id = read_cursor(cursor, filters)
    query = (
        select(MovementSagaRecord)
        .options(defer(MovementSagaRecord.intent_payload), defer(MovementSagaRecord.decision_payload),
                 defer(MovementSagaRecord.state_history), defer(MovementSagaRecord.admission_evidence))
        .where(MovementSagaRecord.created_at <= as_of)
    )
    if start:
        query = query.where(MovementSagaRecord.occurred_at >= start)
    if end:
        query = query.where(MovementSagaRecord.occurred_at < end)
    if state:
        query = query.where(MovementSagaRecord.state == state)
    if reconciliation_required is not None:
        query = query.where(MovementSagaRecord.reconciliation_required.is_(reconciliation_required))
    pending_states = (
        MovementSagaState.OBSERVED,
        MovementSagaState.DIRECTION_RESOLVED,
        MovementSagaState.PHYSICAL_COMMAND_PENDING,
        MovementSagaState.PHYSICAL_COMMAND_ACCEPTED,
    )
    if category == "needs_reconciliation":
        query = query.where(
            or_(
                MovementSagaRecord.reconciliation_required.is_(True),
                MovementSagaRecord.state == MovementSagaState.RECONCILIATION_REQUIRED,
            )
        )
    elif category == "failed":
        query = query.where(
            MovementSagaRecord.reconciliation_required.is_(False),
            MovementSagaRecord.state == MovementSagaState.FAILED,
        )
    elif category == "suppressed":
        query = query.where(
            MovementSagaRecord.reconciliation_required.is_(False),
            MovementSagaRecord.state == MovementSagaState.SUPPRESSED,
        )
    elif category == "pending":
        query = query.where(
            MovementSagaRecord.reconciliation_required.is_(False),
            MovementSagaRecord.state.in_(pending_states),
        )
    elif category == "confirmed":
        query = query.where(
            MovementSagaRecord.reconciliation_required.is_(False),
            MovementSagaRecord.state.in_(
                (MovementSagaState.PRESENCE_COMMITTED, MovementSagaState.COMPLETED)
            ),
        )
    elif category == "unknown":
        known = (
            *pending_states,
            MovementSagaState.PRESENCE_COMMITTED,
            MovementSagaState.COMPLETED,
            MovementSagaState.FAILED,
            MovementSagaState.SUPPRESSED,
            MovementSagaState.RECONCILIATION_REQUIRED,
        )
        query = query.where(
            MovementSagaRecord.reconciliation_required.is_(False),
            ~MovementSagaRecord.state.in_(known),
        )
    if filters["q"]:
        pattern = f"%{filters['q']}%"
        query = query.where(
            or_(
                MovementSagaRecord.registration_number.ilike(pattern),
                MovementSagaRecord.source.ilike(pattern),
            )
        )
    if after_stamp and after_id:
        query = query.where(
            older_than(MovementSagaRecord.occurred_at, MovementSagaRecord.id, after_stamp, after_id)
        )
    rows = (
        await session.scalars(
            query.order_by(
                MovementSagaRecord.occurred_at.desc(), MovementSagaRecord.id.desc()
            ).limit(limit + 1)
        )
    ).all()
    page_rows = rows[:limit]
    next_cursor = (
        write_cursor(as_of, page_rows[-1].occurred_at, page_rows[-1].id, filters)
        if len(rows) > limit
        else None
    )
    return HistoryPage(
        items=[movement_payload(row, include_history=False) for row in page_rows],
        next_cursor=next_cursor,
        as_of=as_of,
    )


@router.get("/movements")
async def list_movements(
    _: Annotated[User, Depends(current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    state: MovementSagaState | None = None,
    reconciliation_required: bool | None = None,
    limit: Annotated[int, Query(ge=1, le=250)] = 100,
) -> list[dict[str, Any]]:
    query = (
        select(MovementSagaRecord)
        .options(defer(MovementSagaRecord.intent_payload), defer(MovementSagaRecord.decision_payload),
                 defer(MovementSagaRecord.state_history), defer(MovementSagaRecord.admission_evidence))
        .order_by(MovementSagaRecord.occurred_at.desc(), MovementSagaRecord.created_at.desc())
        .limit(limit)
    )
    if state:
        query = query.where(MovementSagaRecord.state == state)
    if reconciliation_required is not None:
        query = query.where(MovementSagaRecord.reconciliation_required.is_(reconciliation_required))
    rows = (await session.scalars(query)).all()
    return [movement_payload(row, include_history=False) for row in rows]


@router.get("/movements/{movement_id}")
async def movement_detail(
    movement_id: uuid.UUID,
    user: Annotated[User, Depends(current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    admin = user.role == UserRole.ADMIN
    query = select(MovementSagaRecord).where(MovementSagaRecord.id == movement_id)
    if admin:
        query = query.options(selectinload(MovementSagaRecord.gate_commands))
    row = await session.scalar(query)
    if not row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Movement saga was not found."
        )
    result = movement_payload(row, include_history=admin)
    if row.state == MovementSagaState.SUPPRESSED:
        reason = (row.decision_payload or {}).get("suppression_reason") or (row.intent_payload or {}).get("suppression_reason")
        result["explanation"] = {
            "exact_known_vehicle_plate_already_resolved_in_debounce_window": "The camera repeated a registration that had just been processed.",
            "exact_known_vehicle_plate_already_resolved_in_gate_cycle": "The same vehicle was already recorded during this gate cycle.",
            "visitor_pass_plate_already_resolved_in_debounce_window": "This visitor pass was already matched to the same arrival.",
            "vehicle_session_already_active": "This reading belonged to a movement already in progress.",
        }.get(str(reason), "This reading was suppressed. No new access decision was made.")
    return result


@router.post("/movements/{movement_id}/reconciliation-required")
async def request_movement_reconciliation(
    movement_id: uuid.UUID,
    request: MovementReconciliationRequest,
    user: Annotated[User, Depends(admin_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await _request_review(session, user, "movement", movement_id, request)


@router.post("/events/{event_id}/movement-reconciliation")
async def request_event_movement_reconciliation(
    event_id: uuid.UUID,
    request: MovementReconciliationRequest,
    user: Annotated[User, Depends(admin_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    return await _request_review(session, user, "event", event_id, request)


async def _request_review(
    session: AsyncSession, user: User, target: ReviewTarget, identity: uuid.UUID,
    request: MovementReconciliationRequest,
) -> dict[str, Any]:
    try:
        return await request_reconciliation(session, user, target, identity, request.reason)
    except MutationError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/gate-commands")
async def list_gate_commands(
    _: Annotated[User, Depends(admin_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    state: GateCommandState | None = None,
    requires_reconciliation: bool | None = None,
    limit: Annotated[int, Query(ge=1, le=250)] = 100,
) -> list[dict[str, Any]]:
    query = select(GateCommandRecord).order_by(GateCommandRecord.created_at.desc()).limit(limit)
    if state:
        query = query.where(GateCommandRecord.state == state)
    if requires_reconciliation is not None:
        query = query.where(GateCommandRecord.requires_reconciliation.is_(requires_reconciliation))
    rows = (await session.scalars(query)).all()
    return [gate_command_payload(row) for row in rows]
