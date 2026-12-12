"""Presence scalar compatibility reads and bounded internal presentation."""
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, TypedDict, cast
from zoneinfo import ZoneInfo

from sqlalchemy import func, literal, select, true, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AccessEvent, Person, Presence
from app.models.enums import AccessDecision, AccessDirection, PresenceState

ROSTER_LIMIT = 6


class PresenceRow(TypedDict):
    person_id: str
    display_name: str
    state: Literal["present", "exited", "unknown"]
    last_changed_at: str | None


class PresenceCounts(TypedDict):
    total: int
    present: int
    exited: int
    unknown: int


class PresenceRoster(TypedDict):
    people: list[PresenceRow]
    hidden: int


class PresenceSummary(TypedDict):
    counts: PresenceCounts
    tracked: int
    inside: PresenceRoster
    exited_today: PresenceRoster


def _row(row: Mapping[str, Any]) -> PresenceRow:
    changed: datetime | None = row["last_changed_at"]
    state: PresenceState = row["state"]
    return {"person_id": str(row["person_id"]), "display_name": row["display_name"],
            "state": cast(Literal["present", "exited", "unknown"], state.value),
            "last_changed_at": changed.isoformat() if changed else None}


async def list_presence_in_session(session: AsyncSession) -> list[PresenceRow]:
    """Retain population-sized public ordering; transfer no unused Person fields."""
    rows = (await session.execute(
        select(Presence.person_id, Person.display_name, Presence.state, Presence.last_changed_at)
        .join(Person, Person.id == Presence.person_id).order_by(Presence.updated_at.desc())
    )).mappings().all()
    return [_row(row) for row in rows]


async def presence_summary_in_session(
    session: AsyncSession, *, timezone: ZoneInfo, now: datetime | None = None,
) -> PresenceSummary:
    """One snapshot. A departure is a recorded trip, independent of current presence."""
    start = (now or datetime.now(UTC)).astimezone(timezone).replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    counts = select(
        select(func.count()).select_from(Person).scalar_subquery().label("tracked"),
        func.count().label("total"),
        func.count().filter(Presence.state == PresenceState.PRESENT).label("present"),
        func.count().filter(Presence.state == PresenceState.EXITED).label("exited"),
    ).select_from(Presence).subquery()
    inside = (
        select(Presence.person_id, Person.display_name, Presence.state, Presence.last_changed_at,
               Presence.updated_at, literal(0).label("departures"))
        .join(Person, Person.id == Presence.person_id)
        .where(Presence.state == PresenceState.PRESENT)
        .order_by(Presence.last_changed_at.desc().nulls_last(), Person.display_name.collate("C"),
                  Presence.updated_at.desc(), Presence.person_id)
        .limit(ROSTER_LIMIT)
    )
    # Group within the site's calendar day before limiting. A later return, repeated
    # trip or change of vehicle owner must not rewrite who left today.
    last_exit = func.max(AccessEvent.occurred_at)
    departures = (
        select(AccessEvent.person_id, last_exit.label("last_exit"), func.count().over().label("departures"))
        .where(AccessEvent.decision == AccessDecision.GRANTED, AccessEvent.direction == AccessDirection.EXIT,
               AccessEvent.person_id.is_not(None), AccessEvent.occurred_at >= start,
               AccessEvent.occurred_at < start + timedelta(days=1))
        .group_by(AccessEvent.person_id)
        .order_by(last_exit.desc(), AccessEvent.person_id)
        .limit(ROSTER_LIMIT).subquery()
    )
    roster = union_all(inside, select(
        departures.c.person_id, Person.display_name, literal(PresenceState.EXITED, type_=Presence.state.type),
        departures.c.last_exit, departures.c.last_exit, departures.c.departures,
    ).join(Person, Person.id == departures.c.person_id)).subquery()
    rows = (await session.execute(
        select(counts, roster).select_from(counts).outerjoin(roster, true())
        .order_by(roster.c.last_changed_at.desc().nulls_last(), roster.c.display_name.collate("C"),
                  roster.c.updated_at.desc(), roster.c.person_id)
    )).mappings().all()
    first = rows[0]
    total, present, exited = int(first["total"]), int(first["present"]), int(first["exited"])
    people = [_row(row) for row in rows if row["state"] == PresenceState.PRESENT]
    left = [_row(row) for row in rows if row["state"] == PresenceState.EXITED]
    left_count = max(row["departures"] or 0 for row in rows)
    return {"counts": {"total": total, "present": present, "exited": exited, "unknown": total - present - exited},
            "tracked": first["tracked"],
            "inside": {"people": people, "hidden": present - len(people)},
            "exited_today": {"people": left, "hidden": left_count - len(left)}}
