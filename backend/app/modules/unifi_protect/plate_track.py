"""Bounded, identity-checked OCR frames for one Protect detection."""

import asyncio
import re
from dataclasses import dataclass
from typing import Any

from app.modules.lpr.base import normalize_registration_number
from app.modules.unifi_protect.client import get_event_by_id, get_unifi_protect_track

_PROTECT_ID = re.compile(
    r"(?:[a-f0-9]{24}|[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12})", re.IGNORECASE | re.ASCII
)
_PLATE = re.compile(r"[A-Za-z0-9 -]{3,32}")
_PLATE_KEYS = (
    "licensePlate",
    "license_plate",
    "licencePlate",
    "licence_plate",
    "plate",
    "plateNumber",
    "plate_number",
)
MAX_TRACK_ROWS = 512
_MAX_TIMESTAMP_MS = 253_402_300_799_999  # Last UTC millisecond representable by datetime.


@dataclass(frozen=True, slots=True)
class PlateTrackRequest:
    event_id: str
    camera_id: str

    def valid(self) -> bool:
        return all(isinstance(value, str) and _PROTECT_ID.fullmatch(value)
                   for value in (self.event_id, self.camera_id))

    def matches(self, event: Any) -> bool:
        camera = getattr(event, "camera", None)
        return (getattr(event, "id", None) == self.event_id
                and getattr(event, "camera_id", None) == self.camera_id
                and (camera is None or getattr(camera, "id", None) == self.camera_id))


@dataclass(frozen=True, slots=True)
class PlateFrame:
    plate: str
    timestamp_ms: int


def _camera_matches(data: dict[str, Any], expected: str) -> bool:
    for key in ("camera", "cameraId", "camera_id"):
        value = data.get(key, expected)
        if isinstance(value, dict) and key == "camera":
            value = value.get("id")
        if value != expected:
            return False
    return True


def _identity_matches(data: dict[str, Any], request: PlateTrackRequest) -> bool:
    # The SDK event owns the identity. Additional track and frame fields must agree.
    for key in ("event", "eventId", "event_id"):
        value = data.get(key, request.event_id)
        if isinstance(value, dict) and key == "event":
            if not _camera_matches(value, request.camera_id):
                return False
            value = value.get("id")
        if value != request.event_id:
            return False
    return _camera_matches(data, request.camera_id)


def plate_frames_from_track(track: object, request: PlateTrackRequest) -> tuple[PlateFrame, ...]:
    if not isinstance(track, dict) or not _identity_matches(track, request):
        return ()
    rows = track.get("payload")
    if not isinstance(rows, list) or len(rows) > MAX_TRACK_ROWS:
        return ()
    frames: list[PlateFrame] = []
    for row in rows:
        if not isinstance(row, dict) or not _identity_matches(row, request):
            return ()
        # Frames without OCR are normal. Never infer a plate from a name or
        # confidence value, or drop a malformed observation and keep the rest.
        plate: str | None = None
        for key in _PLATE_KEYS:
            value = row.get(key)
            if value is None or value == "":
                continue
            if not isinstance(value, str) or not _PLATE.fullmatch(value):
                return ()
            candidate = normalize_registration_number(value)
            if not 3 <= len(candidate) <= 12 or (plate and plate != candidate):
                return ()
            plate = candidate
        if plate is not None:
            at = row.get("timestamp")
            if type(at) is not int or not 0 < at <= _MAX_TIMESTAMP_MS:
                return ()
            frames.append(PlateFrame(plate, at))
    return tuple(frames)


async def read_plate_frames(
    api: Any, request: PlateTrackRequest, *, deadline: float
) -> tuple[PlateFrame, ...]:
    """Return every OCR frame, including repeated text, for the verified event."""
    if not request.valid():
        return ()
    event = await get_event_by_id(api, request.event_id)
    if not request.matches(event) or asyncio.get_running_loop().time() >= deadline:
        return ()
    return plate_frames_from_track(await get_unifi_protect_track(api, request.event_id), request)
