import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace as _SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from app.models.enums import AccessDirection
from app.services import restart_backfill
from app.services.restart_backfill import (
    MISSED_EVENT_BACKFILL_OVERLAP,
    MISSED_EVENT_RECONCILIATION_SOURCE,
    MissedAccessEventBackfillService,
    ProtectBackfillCandidate,
    _camera_ids_from_access_event,
    _direction_from_gate_observation,
    backfill_window_start,
    protect_event_ids_from_payload,
)
from app.services.snapshot_recovery import protect_event_id_from_access_event

SimpleNamespace = cast(Any, _SimpleNamespace)


async def test_backfill_redacts_failures_and_propagates_cancellation(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    audit = AsyncMock()
    run = AsyncMock(side_effect=[RuntimeError("private camera data"), asyncio.CancelledError()])
    monkeypatch.setattr(MissedAccessEventBackfillService, "run", run)
    monkeypatch.setattr(restart_backfill, "_audit_backfill_result", audit)

    result = await restart_backfill.backfill_missed_access_events_safely()
    assert (result.errors, result.reason) == (1, "backfill_failed")
    assert "private camera data" not in caplog.text
    assert any(getattr(record, "error_type", None) == "RuntimeError" for record in caplog.records)
    with pytest.raises(asyncio.CancelledError):
        await restart_backfill.backfill_missed_access_events_safely()
    audit.assert_awaited_once_with(result)


def test_backfill_window_uses_previous_runtime_heartbeat() -> None:
    startup = datetime(2026, 5, 2, 10, 0, tzinfo=UTC)
    previous = {"last_heartbeat_at": "2026-05-02T09:57:00+00:00"}

    window_start = backfill_window_start(previous, startup)

    assert window_start == datetime(2026, 5, 2, 9, 57, tzinfo=UTC) - MISSED_EVENT_BACKFILL_OVERLAP


def test_backfill_window_falls_back_to_latest_access_event() -> None:
    startup = datetime(2026, 5, 2, 10, 0, tzinfo=UTC)
    latest_event_at = datetime(2026, 5, 2, 9, 40, tzinfo=UTC)

    window_start = backfill_window_start({}, startup, latest_event_at=latest_event_at)

    assert window_start == latest_event_at - MISSED_EVENT_BACKFILL_OVERLAP


def test_protect_event_id_extraction_includes_backfill_payloads() -> None:
    payload = {
        "best": {"alarm": {"triggers": [{"eventId": "webhook-event"}]}},
        "protect_evidence": {"event_id": "backfill-event"},
        "backfill": {"protect_event_id": "manual-backfill-event"},
        "vehicle_session": {"protect_event_ids": ["session-event"]},
    }

    assert protect_event_ids_from_payload(payload) == {
        "webhook-event",
        "backfill-event",
        "manual-backfill-event",
        "session-event",
    }
    assert protect_event_id_from_access_event(SimpleNamespace(raw_payload=payload)) == "webhook-event"
    assert protect_event_id_from_access_event(
        SimpleNamespace(raw_payload={"protect_evidence": {"event_id": "backfill-event"}})
    ) == "backfill-event"


def test_camera_id_extraction_includes_vehicle_session_payloads() -> None:
    event = SimpleNamespace(
        raw_payload={
            "best": {"cameraId": "webhook-camera"},
            "vehicle_session": {"camera_id": "session-camera"},
            "protect_evidence": {"event": {"camera_id": "protect-camera"}},
        }
    )

    assert _camera_ids_from_access_event(event) == {"webhook-camera", "session-camera", "protect-camera"}


def test_gate_observation_direction_for_backfill() -> None:
    assert _direction_from_gate_observation(SimpleNamespace(state="closed")) == AccessDirection.ENTRY
    assert _direction_from_gate_observation(SimpleNamespace(state="open")) == AccessDirection.EXIT
    assert _direction_from_gate_observation(SimpleNamespace(state="opening")) == AccessDirection.EXIT
    assert _direction_from_gate_observation(SimpleNamespace(state="unknown")) is None


def test_reconciliation_service_uses_reconciliation_labels() -> None:
    service = MissedAccessEventBackfillService(source=MISSED_EVENT_RECONCILIATION_SOURCE)

    assert service._audit_backfill_action() == "access_event.reconciled"
    assert service._backfill_payload_source() == "protect_reconciliation"


@pytest.mark.asyncio
async def test_reconciliation_candidate_suppresses_trailing_ocr_noise_after_known_arrival() -> None:
    service = MissedAccessEventBackfillService(source=MISSED_EVENT_RECONCILIATION_SOURCE)
    arrival = SimpleNamespace(
        id="event-1",
        registration_number="MD25VNO",
        raw_payload={"vehicle_session": {"camera_id": "gate-camera"}},
    )
    candidate = ProtectBackfillCandidate(
        protect_event_id="protect-ocr-noise",
        registration_number="ADZ5U",
        captured_at=datetime(2026, 5, 15, 22, 11, 11, tzinfo=UTC),
        confidence=0.9,
        camera_id="gate-camera",
        camera_name="Gate",
        protect_event={},
        track_candidate={},
    )

    class FakeRows:
        def all(self):
            return [arrival]

    class FakeSession:
        async def scalars(self, _statement):
            return FakeRows()

    assert await service._recent_known_arrival_for_candidate(FakeSession(), candidate) is arrival


@pytest.mark.asyncio
async def test_candidate_from_protect_track_normalizes_plate_and_confidence() -> None:
    class FakeProtect:
        async def event_lpr_track(self, event_id):
            assert event_id == "protect-1"
            return {
                "event": {
                    "id": "protect-1",
                    "camera_id": "camera-1",
                    "camera_name": "Gate",
                    "start": "2026-05-02T09:59:00+00:00",
                },
                "observations": [
                    {
                        "registration_number": "pe70 dhx",
                        "captured_at": "2026-05-02T09:59:01+00:00",
                        "confidence": 92,
                        "confidence_scale": "0_100",
                    }
                ],
            }

    candidate = await MissedAccessEventBackfillService()._candidate_from_protect_event(
        FakeProtect().event_lpr_track,
        {
            "id": "protect-1",
            "type": "smartDetectZone",
            "smart_detect_types": ["licensePlate", "vehicle"],
        },
    )

    assert candidate is not None
    assert candidate.registration_number == "PE70DHX"
    assert candidate.captured_at == datetime(2026, 5, 2, 9, 59, 1, tzinfo=UTC)
    assert candidate.confidence == 0.92
    assert candidate.camera_name == "Gate"


@pytest.mark.asyncio
async def test_candidate_from_protect_event_ignores_generic_vehicle_or_face_tracks() -> None:
    class FakeProtect:
        async def event_lpr_track(self, event_id):
            raise AssertionError("Generic non-LPR smart-detect events should not be probed for plates.")

    candidate = await MissedAccessEventBackfillService()._candidate_from_protect_event(
        FakeProtect().event_lpr_track,
        {
            "id": "protect-1",
            "type": "smartDetectZone",
            "camera_name": "Gate",
            "smart_detect_types": ["face", "vehicle"],
        },
    )

    assert candidate is None
