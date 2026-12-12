"""The only image egress is an explicitly enabled, freshly checked direction request."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.ai import providers
from app.services import integration_testing
from app.services.access import evidence, recovery_camera

pytestmark = pytest.mark.asyncio


def runtime(enabled=True, key="synthetic"):
    return SimpleNamespace(automatic_openai_analysis_enabled=enabled, openai_api_key=key,
                           openai_base_url="https://synthetic.invalid/v1", openai_model="synthetic",
                           llm_timeout_seconds=2, site_timezone="UTC",
                           unifi_protect_snapshot_width=640, unifi_protect_snapshot_height=360)


@pytest.mark.parametrize("config", [runtime(False), runtime(key=""), runtime(key="  ")])
async def test_local_or_missing_key_blocks_collection_and_transmission(monkeypatch, config):
    blocked = AsyncMock(return_value=config)
    snapshot = AsyncMock()
    frames = AsyncMock()
    monkeypatch.setattr(providers, "get_fresh_runtime_config", blocked)
    monkeypatch.setattr(evidence, "get_fresh_runtime_config", blocked)
    monkeypatch.setattr(recovery_camera, "get_fresh_runtime_config", blocked)
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kw: pytest.fail("unexpected image transport"))
    monkeypatch.setattr(evidence, "get_unifi_protect_service", lambda: SimpleNamespace(snapshot=snapshot))
    monkeypatch.setattr(recovery_camera, "get_unifi_protect_service", lambda: SimpleNamespace(direction_frames=frames))
    with pytest.raises(PermissionError):
        await providers.analyze_automatic_frames("Inert", ((b"image", "image/jpeg"),))
    assert (await recovery_camera.recovery_camera(SimpleNamespace(), None))["reason"] == "automatic_analysis_disabled"
    # The resolver may hold an earlier config from before revocation.
    result = await evidence.AccessEvidenceResolver(runtime())._resolve_duplicate_arrival_with_camera(
        SimpleNamespace(), SimpleNamespace())
    assert result["reason"] == "automatic_analysis_disabled"
    snapshot.assert_not_awaited()
    frames.assert_not_awaited()


async def test_opt_out_during_snapshot_prevents_send(monkeypatch):
    snapshot = AsyncMock(return_value=SimpleNamespace(content=b"inert", content_type="image/jpeg"))
    monkeypatch.setattr(evidence, "get_unifi_protect_service", lambda: SimpleNamespace(snapshot=snapshot))
    monkeypatch.setattr(evidence, "get_fresh_runtime_config", AsyncMock(return_value=runtime()))
    monkeypatch.setattr(providers, "get_fresh_runtime_config", AsyncMock(return_value=runtime(False)))
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kw: pytest.fail("consent revoked"))
    result = await evidence.AccessEvidenceResolver()._resolve_duplicate_arrival_with_camera(
        SimpleNamespace(registration_number="SYN"), SimpleNamespace(id=1))
    snapshot.assert_awaited_once()
    assert result["direction"] == "unknown" and result["error"] == "PermissionError"


@pytest.mark.parametrize("count", [1, 2])
async def test_automatic_analysis_sends_ordered_frames_to_configured_openai(monkeypatch, count):
    config = runtime()
    monkeypatch.setattr(providers, "get_fresh_runtime_config", AsyncMock(return_value=config))
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"output_text": "test"} if count == 1 else {
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "test"}]}]})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    frames = ((b"a", "image/jpeg"), (b"b", "image/png"))[:count]
    assert await providers.analyze_automatic_frames("Direction", frames) == "test"
    request, = requests
    assert str(request.url) == "https://synthetic.invalid/v1/responses"
    body = json.loads(request.content)
    assert body["model"] == "synthetic"
    prompt, *images = body["input"][0]["content"]
    assert prompt == {"type": "input_text", "text": "Direction"}
    assert [image["image_url"] for image in images] == [
        "data:image/jpeg;base64,YQ==", "data:image/png;base64,Yg=="][:count]


@pytest.mark.parametrize("provider", ["gemini", "claude", "anthropic", "ollama"])
async def test_retired_connections_are_rejected_before_loading_settings(provider):
    with pytest.raises(ValueError, match="Unsupported integration"):
        await integration_testing.test_integration_connection(provider, {})
