"""Synthetic event tracks, no provider or intake worker."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.modules.lpr.ubiquiti import UbiquitiLprAdapter, single_plate_event
from app.modules.unifi_protect.plate_track import PlateFrame, PlateTrackRequest
from app.services.access import plate_correction as correction

EVENT = "11111111-2222-3333-4444-555555555555"
CAMERA = "abcdef0123456789abcdef01"
REQUEST = PlateTrackRequest(EVENT, CAMERA)
RUNTIME = SimpleNamespace(lpr_debounce_quiet_seconds=2.5, lpr_debounce_max_seconds=6.0)


def webhook():
    return UbiquitiLprAdapter().to_plate_read({
        "alarm": {"triggers": [{
            "key": "license_plate_unknown", "eventId": EVENT, "value": "ABC",
            "sourceEvent": {"camera": CAMERA, "smartDetectTypes": ["licensePlate"]},
        }]},
    })


def test_event_must_belong_to_the_only_trigger_and_the_original_candidate():
    read = webhook()
    assert single_plate_event(read) == (EVENT, CAMERA)
    assert single_plate_event(replace(read, source="another")) is None
    assert single_plate_event(replace(read, candidate_registration_numbers=("ABC", "ABCD"))) is None
    assert single_plate_event(replace(read, registration_number="ABX",
                                      candidate_registration_numbers=("ABX",))) is None
    triggers = read.raw_payload["alarm"]["triggers"]
    assert single_plate_event(replace(read, raw_payload={**read.raw_payload, "triggers": triggers})) is None
    triggers.append(dict(triggers[0]))
    assert single_plate_event(read) is None
    triggers.pop()
    del triggers[0]["sourceEvent"]["camera"]
    assert single_plate_event(read) is None


@pytest.mark.parametrize("key", ["event_id", "cameraId", "key", "value"])
def test_contradictory_trigger_details_are_ineligible(key):
    read = webhook()
    read.raw_payload["alarm"]["triggers"][0][key] = "motion"
    assert single_plate_event(read) is None


def observed(*frames):
    return tuple(PlateFrame(plate, 10_000 + offset) for plate, offset in frames)


def match(*frames):
    return correction.track_match("ABC", observed(*frames), captured_ms=10_000, now_ms=11_000)


def test_distinct_later_extensions_count_once_each_regardless_of_order():
    # The first complete reading can precede the webhook timestamp.
    result = match(("ABC673", -271), ("ABC", -839), ("ABC673", -488), ("ABC673", -271))
    assert result == correction.TrackMatch("ABC673", 2, "ABC", 9161, 9729)


def test_late_agreement_is_harmless_but_cannot_supply_a_missing_vote_or_hide_conflict():
    prefix = ("ABC", -989)
    first, second = ("ABC673", -647), ("ABC673", -296)
    late = ("ABC673", 2712)

    def recorded(*frames):
        return correction.track_match("ABC", observed(prefix, *frames), captured_ms=10_000, now_ms=16_000)

    assert recorded(first, second, late) == correction.TrackMatch("ABC673", 3, "ABC", 9011, 9704)
    assert recorded(first, late) is None
    assert recorded(first, second, ("ABC999", 2712)) == correction.TrackMatch(None, 0)
    assert recorded(first, second, ("ABC", 2712)) == correction.TrackMatch(None, 0)
    assert recorded(first, second, ("ABC673", 6001)) is None


@pytest.mark.parametrize("frames", [
    (), (("ABC", -839),), (("ABC673", -488), ("ABC673", -271)),
    (("ABC", -839), ("ABC673", -488), ("ABC673", -488)),
    (("ABC", -2600), ("ABC673", -488), ("ABC673", -271)),
    (("ABC", -839), ("ABC673", -488), ("ABC673", 1001)),
])
def test_incomplete_or_out_of_time_evidence_cannot_correct(frames):
    assert match(*frames) is None


@pytest.mark.parametrize("other", [
    (("ABC673", -491), ("ABC673", -270), ("ABC674", 29)),
    (("XYZ123", -490), ("XYZ123", -279)),
    (("ABC673", -980), ("ABC673", -275)),
    (("ABC673", -839), ("ABC673", -275)),
])
def test_mixed_or_reversed_observations_never_select_an_identity(other):
    assert match(("ABC", -839), *other) == correction.TrackMatch(None, 0)


@pytest.mark.parametrize("age", [-10, 3, 60])
async def test_outside_quiet_period_never_opens_a_probe(age):
    read = replace(webhook(), captured_at=datetime.now(UTC) - timedelta(seconds=age))
    tracks = SimpleNamespace(plate_frames=AsyncMock())
    assert await correction.correct_unmatched_plate(
        read, tracks, RUNTIME, received_at=datetime.now(UTC), wake=lambda: None, wait_if_idle=AsyncMock(),
    ) == (read, None)
    tracks.plate_frames.assert_not_called()


async def test_incomplete_track_has_at_most_one_recheck_with_original_deadline(monkeypatch):
    monkeypatch.setattr(correction, "RECHECK_SECONDS", 0)
    read = webhook()
    at = int(read.captured_at.timestamp() * 1000)
    original = (PlateFrame("ABC", at - 839), PlateFrame("ABC673", at - 488))
    updated = (*original, PlateFrame("ABC673", at - 271))
    deadline = asyncio.get_running_loop().time() + 1
    conflicting = (original[0], PlateFrame("ABC987", at - 400), PlateFrame("ABC987", at - 100))
    for snapshot, expected in (
        (original, None),
        (updated, correction.TrackMatch("ABC673", 2, "ABC", at - 839, at - 271)),
        (conflicting, correction.TrackMatch(None, 0)),
    ):
        tracks = SimpleNamespace(plate_frames=AsyncMock(side_effect=[original, snapshot]))
        assert await correction._probe(tracks, REQUEST, read, deadline, set()) == expected
        assert tracks.plate_frames.await_count == 2
        assert all(call.kwargs["deadline"] == deadline for call in tracks.plate_frames.await_args_list)


async def test_probe_timeout_and_cancellation_keep_distinct_meanings():
    tracks = SimpleNamespace(plate_frames=AsyncMock(side_effect=TimeoutError))
    deadline = asyncio.get_running_loop().time() + 1
    assert await correction._probe(tracks, REQUEST, webhook(), deadline, set()) is None
    tracks.plate_frames.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await correction._probe(tracks, REQUEST, webhook(), deadline, set())
