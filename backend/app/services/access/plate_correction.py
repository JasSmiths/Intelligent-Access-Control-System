"""One frame rule for live and historical Alarm Manager prefix corrections."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Protocol

from app.db.session import AsyncSessionLocal
from app.modules.lpr.base import PlateRead
from app.modules.lpr.ubiquiti import single_plate_event
from app.modules.unifi_protect.plate_track import PlateFrame, PlateTrackRequest
from app.services.access.completion_database import access_session
from app.services.access.pipeline_contracts import PlateCheck
from app.services.access.plate_matching import PlateMatch, exact_plate_match, has_plate_extension
from app.services.access.reads import KNOWN_VEHICLE_PLATE_MATCH_PAYLOAD_KEY
from app.services.settings import RuntimeConfig
from app.services.unifi_protect_contracts import PlateUpdate
from app.services.visitor_passes import get_visitor_pass_service

# Listening is interruptible. It never replenishes the shared provider budget.
PROBE_BUDGET_SECONDS = 0.65
RECHECK_SECONDS = 0.25
MAX_FRAME_AGE_MS = 2500
MAX_PREFIX_WAIT_SECONDS = 6.0


class PlateTracks(Protocol):
    def watch_plate(
        self, request: PlateTrackRequest, prefix: str, wake: Callable[[], None],
    ) -> AbstractContextManager[PlateUpdate | None]: ...

    async def plate_frames(
        self, request: PlateTrackRequest, *, deadline: float
    ) -> tuple[PlateFrame, ...]: ...


@dataclass(frozen=True, slots=True)
class TrackMatch:
    plate: str | None  # A conflicting track is ambiguous, including for generic passes.
    frame_count: int
    prefix: str = ""
    first_ms: int = 0
    confirmed_ms: int = 0

    def fits(self, captured_ms: int) -> bool:
        return (captured_ms - MAX_FRAME_AGE_MS <= self.first_ms
                < self.confirmed_ms <= captured_ms + MAX_FRAME_AGE_MS)


def track_match(
    prefix: str, frames: tuple[PlateFrame, ...], *, captured_ms: int | None, now_ms: int,
    previous: frozenset[str] = frozenset(),
) -> TrackMatch | None:
    """Require the original OCR, followed by the same extension on distinct frames."""
    if not frames or any(frame.timestamp_ms > now_ms for frame in frames):
        return None
    original = {frame.timestamp_ms for frame in frames if frame.plate == prefix}
    if not original:
        return None
    other = {frame.plate for frame in frames if frame.plate != prefix}
    if not other:
        return None
    if len(other | previous) != 1:
        return TrackMatch(None, 0)
    full = next(iter(other))
    times = sorted({frame.timestamp_ms for frame in frames if frame.plate == full})
    if not full.startswith(prefix) or times[0] <= max(original):
        return TrackMatch(None, 0)
    if len(times) < 2:
        return None
    # The prefix and two votes must be timely. Later frames still veto a
    # contradiction. Discovery checks the bounds against the original webhook
    # when it joins the saved candidate to that decision.
    match = TrackMatch(full, len(times), prefix, min(original), times[1])
    return match if captured_ms is None or match.fits(captured_ms) else None


async def _probe(
    tracks: PlateTracks, request: PlateTrackRequest, read: PlateRead, deadline: float,
    previous: set[str], *, attempts: int = 2,
) -> TrackMatch | None:
    loop = asyncio.get_running_loop()
    captured_ms = int(read.captured_at.timestamp() * 1000)
    try:
        async with asyncio.timeout_at(deadline):
            for attempt in range(attempts):
                if loop.time() >= deadline:
                    return None
                frames = await tracks.plate_frames(request, deadline=deadline)
                if not frames or loop.time() >= deadline:
                    return None
                match = track_match(
                    read.registration_number, frames, captured_ms=captured_ms,
                    now_ms=int(datetime.now(UTC).timestamp() * 1000), previous=frozenset(previous),
                )
                # Earlier readings can veto a contradiction, never supply
                # extra votes for a plate in the next snapshot.
                previous.update(f.plate for f in frames if f.plate != read.registration_number)
                if match or attempt + 1 == attempts or loop.time() + RECHECK_SECONDS >= deadline:
                    return match
                await asyncio.sleep(RECHECK_SECONDS)
    except TimeoutError:
        return None
    return None


async def correct_unmatched_plate(
    read: PlateRead, tracks: PlateTracks, runtime: RuntimeConfig,
    *, received_at: datetime, wake: Callable[[], None],
    wait_if_idle: Callable[[float], Awaitable[None]],
) -> tuple[PlateRead, PlateCheck | None]:
    identity = single_plate_event(read)
    if not identity or not 3 <= len(read.registration_number) < 12:
        return read, None
    age = (datetime.now(UTC) - read.captured_at).total_seconds()
    quiet = min(runtime.lpr_debounce_quiet_seconds, runtime.lpr_debounce_max_seconds)
    if not 0 <= age < quiet:
        return read, None
    loop = asyncio.get_running_loop()
    now = loop.time()
    listen_until = now + min(quiet, MAX_FRAME_AGE_MS / 1000) - age
    deadline = min(now + PROBE_BUDGET_SECONDS, listen_until)
    async with access_session(AsyncSessionLocal) as session:
        if await get_visitor_pass_service().has_specific_match(
            session, occurred_at=read.captured_at, registration_number=read.registration_number,
        ):
            return read, None
    request = PlateTrackRequest(*identity)
    check = PlateCheck()
    previous: set[str] = set()
    with tracks.watch_plate(request, read.registration_number, wake) as update:
        evidence = await _probe(tracks, request, read, deadline, previous)
        if (evidence is None and update and not update.plate and update.stamp.current()
                and loop.time() < deadline):
            remaining = deadline - loop.time()
            limit = now + min(runtime.lpr_debounce_max_seconds, MAX_PREFIX_WAIT_SECONDS) - age
            if limit > listen_until:
                async with access_session(AsyncSessionLocal) as session:
                    if await has_plate_extension(session, read.registration_number):
                        listen_until = limit
            if not update.plate and update.stamp.current():
                await wait_if_idle(listen_until)
            deadline = min(listen_until, loop.time() + remaining)
        if (update and update.plate and update.received_at and update.stamp.current()
                and loop.time() < listen_until):
            check.hint_ms = round((update.received_at - received_at).total_seconds() * 1000, 3)
            previous.add(update.plate)
            if evidence is None and len(previous) == 1 and not update.conflicting and loop.time() < deadline:
                check.websocket_recheck = True
                evidence = await _probe(tracks, request, read, deadline, previous, attempts=1)
                if not update.stamp.current():
                    return read, check
            if update.conflicting or len(previous) > 1:
                evidence = TrackMatch(None, 0)
    if evidence is None:
        return read, check

    threshold = runtime.lpr_similarity_threshold
    match: PlateMatch
    if evidence.plate is None:
        match = {
            "outcome": "ambiguous", "registration_number": None, "normalized_registration_number": None,
            "detected_registration_number": read.registration_number, "exact": False,
            "similarity": 0.0, "threshold": threshold,
        }
    else:
        async with access_session(AsyncSessionLocal) as session:
            if check.websocket_recheck and await get_visitor_pass_service().has_specific_match(
                session, occurred_at=read.captured_at, registration_number=read.registration_number,
            ):
                return read, check
            exact = await exact_plate_match(session, (evidence.plate,), threshold)
        if not exact:
            check.outcome = "unregistered"
            return read, check  # Never apply fuzzy matching to an inferred extension.
        match = exact
        match["detected_registration_number"] = read.registration_number
        # The full track plate matched exactly, but the original webhook did
        # not. Keep the ordinary quiet wait and exact-only recovery restrictions.
        match["exact"] = False
        if match["outcome"] != "ambiguous":
            match["outcome"] = "corrected"

    if match["outcome"] == "corrected":
        check.outcome = "corrected"
        check.confirmed_ms = round((datetime.now(UTC) - received_at).total_seconds() * 1000, 3)
    else:
        check.outcome = "ambiguous"
    annotation = {
        **match,
        "protect_track": {
            "event_id": request.event_id,
            "camera_id": request.camera_id,
            "frame_count": evidence.frame_count,
        },
    }
    return replace(
        read, registration_number=match["registration_number"] or read.registration_number,
        raw_payload={**read.raw_payload, KNOWN_VEHICLE_PLATE_MATCH_PAYLOAD_KEY: annotation},
    ), check
