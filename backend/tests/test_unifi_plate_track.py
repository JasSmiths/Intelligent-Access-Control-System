"""Live plate evidence uses inert SDK doubles and the real operation lifetime."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.modules.unifi_protect.plate_track import MAX_TRACK_ROWS, PlateFrame, PlateTrackRequest
from app.services.unifi_protect import UnifiProtectIntegrationService
from app.services.unifi_protect_operations import ProtectOperations

EVENT = "11111111-2222-3333-4444-555555555555"
CAMERA = "abcdef0123456789abcdef01"
REQUEST = PlateTrackRequest(EVENT, CAMERA)
AT = 1777394788086
ROW = {"timestamp": AT, "licensePlate": "AB12 CDE"}


@pytest.fixture
def running():
    service = UnifiProtectIntegrationService()
    api = SimpleNamespace(
        get_event=AsyncMock(return_value=SimpleNamespace(id=EVENT, camera_id=CAMERA)),
        api_request_obj=AsyncMock(return_value={"payload": [ROW]}),
    )
    service._api = api
    service._operations = ProtectOperations(lambda: service._api is api)
    return service, api


def deadline():
    return asyncio.get_running_loop().time() + 2


async def test_verifies_one_event_and_preserves_each_direct_ocr_frame(running):
    service, api = running
    api.api_request_obj.return_value = {
        "event": {"id": EVENT, "camera": CAMERA},
        "cameraId": CAMERA,
        "payload": [
            {"timestamp": AT - 1, "name": "NO123"},
            {"timestamp": AT, "licensePlate": "ab1"},
            {**ROW, "timestamp": AT + 350},
            {"timestamp": AT + 450, "licensePlate": "ab12-cde"},
        ],
    }
    assert await service.plate_frames(REQUEST, deadline=deadline()) == (
        PlateFrame("AB1", AT),
        PlateFrame("AB12CDE", AT + 350),
        PlateFrame("AB12CDE", AT + 450),
    )
    api.get_event.assert_awaited_once_with(EVENT)
    api.api_request_obj.assert_awaited_once_with(f"events/{EVENT}/smartDetectTrack")


@pytest.mark.parametrize("identity", ["", "../events", EVENT + "?q=1", "x" * 24, CAMERA + "/"])
async def test_rejects_untrusted_identity_before_sdk_lookup(running, identity):
    service, api = running
    for request in (PlateTrackRequest(identity, CAMERA), PlateTrackRequest(EVENT, identity)):
        assert await service.plate_frames(request, deadline=deadline()) == ()
    api.get_event.assert_not_awaited()
    api.api_request_obj.assert_not_awaited()


@pytest.mark.parametrize("event_id,camera_id", [(CAMERA, CAMERA), (EVENT, EVENT), (EVENT, None)])
async def test_sdk_mismatch_prevents_track_read(running, event_id, camera_id):
    service, api = running
    api.get_event.return_value = SimpleNamespace(id=event_id, camera_id=camera_id)
    assert await service.plate_frames(REQUEST, deadline=deadline()) == ()
    api.api_request_obj.assert_not_awaited()


async def test_cached_event_with_conflicting_camera_cannot_supply_frames(running):
    service, api = running
    event = SimpleNamespace(id=EVENT, camera_id=CAMERA, camera=SimpleNamespace(id=EVENT))
    api.bootstrap = SimpleNamespace(events={EVENT: event})
    assert await service.plate_frames(REQUEST, deadline=deadline()) == ()
    api.get_event.assert_not_awaited()
    api.api_request_obj.assert_not_awaited()


@pytest.mark.parametrize(
    "track",
    [
        None,
        {"payload": "bad"},
        {"payload": [ROW] * (MAX_TRACK_ROWS + 1)},
        {"payload": [ROW, True]},
        {"payload": [ROW], "event": {"id": EVENT, "camera": EVENT}},
        {"payload": [ROW], "event": EVENT, "eventId": CAMERA},
        {"payload": [ROW], "cameraId": EVENT},
        {"payload": [ROW, {**ROW, "event_id": CAMERA}]},
        {"payload": [ROW, {**ROW, "camera_id": EVENT}]},
        {"payload": [ROW, {**ROW, "plate": "OTHER"}]},
        {"payload": [ROW, {**ROW, "licensePlate": ["AB12CDE"]}]},
        {"payload": [ROW, {**ROW, "licensePlate": "AB!12 CDE"}]},
        {"payload": [ROW, {**ROW, "licensePlate": "A" * 1000}]},
        {"payload": [ROW, {**ROW, "timestamp": True}]},
        {"payload": [ROW, {**ROW, "timestamp": -1}]},
        {"payload": [ROW, {"licensePlate": "AB12CDE"}]},
    ],
)
async def test_discards_invalid_or_conflicting_track_as_a_whole(running, track):
    service, api = running
    api.api_request_obj.return_value = track
    assert await service.plate_frames(REQUEST, deadline=deadline()) == ()


async def test_no_bootstrap_or_late_admission(running):
    service, api = running
    service._ensure_api = AsyncMock(side_effect=AssertionError("unexpected connection"))
    assert await service.plate_frames(REQUEST, deadline=0) == ()
    service._operations.close_admission()
    assert await service.plate_frames(REQUEST, deadline=deadline()) == ()
    service._api = None
    assert await service.plate_frames(REQUEST, deadline=deadline()) == ()
    service._ensure_api.assert_not_called()
    api.get_event.assert_not_awaited()


@pytest.mark.parametrize("operation", ["get_event", "api_request_obj"])
async def test_sdk_failure_never_exposes_provider_detail(running, operation, caplog):
    service, api = running
    getattr(api, operation).side_effect = RuntimeError("private sdk failure")
    assert await service.plate_frames(REQUEST, deadline=deadline()) == ()
    assert "private sdk failure" not in caplog.text


async def test_obsolete_provider_result_is_discarded(running):
    service, api = running

    async def replace_provider(path):
        service._provider_generation += 1
        return {"payload": [ROW]}

    api.api_request_obj.side_effect = replace_provider
    assert await service.plate_frames(REQUEST, deadline=deadline()) == ()


async def test_cancellation_is_not_treated_as_absent_evidence(running):
    service, api = running
    api.api_request_obj.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await service.plate_frames(REQUEST, deadline=deadline())
    assert service._operations.active == 0


async def test_deadline_is_owned_by_sdk_operation(running):
    service, api = running

    async def stalled(path):
        await asyncio.Event().wait()

    api.api_request_obj.side_effect = stalled
    async with asyncio.timeout(2):
        until = asyncio.get_running_loop().time() + 0.05
        assert await service.plate_frames(REQUEST, deadline=until) == ()
    assert service._operations.active == 0
