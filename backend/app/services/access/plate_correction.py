"""Corroborate an unmatched, live Alarm Manager prefix before window classification."""

import asyncio
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Protocol

from app.db.session import AsyncSessionLocal
from app.modules.lpr.base import PlateRead
from app.modules.lpr.ubiquiti import single_plate_event
from app.modules.unifi_protect.plate_track import PlateFrame, PlateTrackRequest
from app.services.access.completion_database import access_session
from app.services.access.plate_matching import PlateMatch, exact_plate_match
from app.services.access.reads import KNOWN_VEHICLE_PLATE_MATCH_PAYLOAD_KEY
from app.services.settings import RuntimeConfig
from app.services.visitor_passes import get_visitor_pass_service

# This runs on the serial intake worker. Never wait out a debounce window or
# give a retry its own budget. Slow/offline Protect leaves normal intake intact.
PROBE_BUDGET_SECONDS = 0.65
RECHECK_SECONDS = 0.25
MAX_FRAME_AGE_MS = 2500


class PlateTracks(Protocol):
    async def plate_frames(
        self, request: PlateTrackRequest, *, deadline: float
    ) -> tuple[PlateFrame, ...]: ...


@dataclass(frozen=True, slots=True)
class TrackMatch:
    plate: str | None  # A conflicting track is ambiguous, including for generic passes.
    frame_count: int


def track_match(
    prefix: str, frames: tuple[PlateFrame, ...], *, captured_ms: int, now_ms: int,
    previous: frozenset[str] = frozenset(),
) -> TrackMatch | None:
    """Require the original OCR, followed by the same extension on distinct frames."""
    latest_ms = min(now_ms, captured_ms + MAX_FRAME_AGE_MS)
    if not frames or any(
        not captured_ms - MAX_FRAME_AGE_MS <= frame.timestamp_ms <= latest_ms for frame in frames
    ):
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
    times = {frame.timestamp_ms for frame in frames if frame.plate == full}
    if not full.startswith(prefix) or min(times) <= max(original):
        return TrackMatch(None, 0)
    return TrackMatch(full, len(times)) if len(times) >= 2 else None


async def _probe(
    tracks: PlateTracks, request: PlateTrackRequest, read: PlateRead, deadline: float,
) -> TrackMatch | None:
    loop = asyncio.get_running_loop()
    captured_ms = int(read.captured_at.timestamp() * 1000)
    previous: frozenset[str] = frozenset()
    try:
        async with asyncio.timeout_at(deadline):
            for attempt in range(2):
                if loop.time() >= deadline:
                    return None
                frames = await tracks.plate_frames(request, deadline=deadline)
                if not frames or loop.time() >= deadline:
                    return None
                match = track_match(
                    read.registration_number, frames, captured_ms=captured_ms,
                    now_ms=int(datetime.now(UTC).timestamp() * 1000), previous=previous,
                )
                if match or attempt or loop.time() + RECHECK_SECONDS >= deadline:
                    return match
                # Earlier readings can veto a contradiction, never supply
                # extra votes for a plate in the next snapshot.
                previous = frozenset(f.plate for f in frames if f.plate != read.registration_number)
                await asyncio.sleep(RECHECK_SECONDS)
    except TimeoutError:
        return None
    return None


async def correct_unmatched_plate(
    read: PlateRead, tracks: PlateTracks, runtime: RuntimeConfig,
) -> PlateRead:
    identity = single_plate_event(read)
    if not identity or not 3 <= len(read.registration_number) < 12:
        return read
    age = (datetime.now(UTC) - read.captured_at).total_seconds()
    quiet = min(runtime.lpr_debounce_quiet_seconds, runtime.lpr_debounce_max_seconds)
    if not 0 <= age < quiet:
        return read
    deadline = asyncio.get_running_loop().time() + min(PROBE_BUDGET_SECONDS, quiet - age)
    async with access_session(AsyncSessionLocal) as session:
        if await get_visitor_pass_service().has_specific_match(
            session, occurred_at=read.captured_at, registration_number=read.registration_number,
        ):
            return read
    request = PlateTrackRequest(*identity)
    evidence = await _probe(tracks, request, read, deadline)
    if evidence is None:
        return read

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
            exact = await exact_plate_match(session, (evidence.plate,), threshold)
        if not exact:
            return read  # Never apply fuzzy matching to an inferred extension.
        match = exact
        match["detected_registration_number"] = read.registration_number
        # The full track plate matched exactly, but the original webhook did
        # not. Keep the ordinary quiet wait and exact-only recovery restrictions.
        match["exact"] = False
        if match["outcome"] != "ambiguous":
            match["outcome"] = "corrected"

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
    )
