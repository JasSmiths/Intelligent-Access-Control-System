"""OpenAI transport for the two automatic gate direction checks."""
import base64
from typing import Any

import httpx

from app.services.settings import RuntimeConfig, get_fresh_runtime_config


async def test_openai_connection(config: RuntimeConfig) -> None:
    """Explicit connection check. Never submit an image."""
    if not config.openai_api_key:
        raise ValueError("The OpenAI API key is required.")
    async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
        response = await client.get(
            f"{config.openai_base_url.rstrip('/')}/models",
            headers={"Authorization": f"Bearer {config.openai_api_key}"},
        )
    if response.status_code >= 400:
        raise ValueError(f"OpenAI returned HTTP {response.status_code}.")


def automatic_camera_allowed(config: RuntimeConfig) -> bool:
    return config.automatic_openai_analysis_enabled is True and bool(config.openai_api_key.strip())


async def analyze_automatic_frames(prompt: str, images: tuple[tuple[bytes, str], ...]) -> str:
    """Recheck consent after acquiring one snapshot or two recorded frames."""
    config = await get_fresh_runtime_config()
    if not automatic_camera_allowed(config):
        raise PermissionError("Automatic OpenAI analysis is disabled.")
    if len(images) not in (1, 2):
        raise ValueError("Expected one snapshot or two recorded frames.")
    content = [{"type": "input_text", "text": prompt}]
    for image, mime in images:
        encoded = base64.b64encode(image).decode("ascii")
        content.append({"type": "input_image", "image_url": f"data:{mime};base64,{encoded}", "detail": "auto"})
    async with httpx.AsyncClient(timeout=config.llm_timeout_seconds, trust_env=False) as client:
        response = await client.post(
            f"{config.openai_base_url.rstrip('/')}/responses",
            headers={"Authorization": f"Bearer {config.openai_api_key}"},
            json={"model": config.openai_model, "input": [{"role": "user", "content": content}]},
        )
    if response.status_code >= 400:
        raise RuntimeError(f"OpenAI returned HTTP {response.status_code}.")
    return _extract_text(response.json())


def _extract_text(data: dict[str, Any]) -> str:
    if isinstance(data.get("output_text"), str):
        return data["output_text"]
    return "\n".join(
        content["text"] for item in data.get("output", []) if item.get("type") == "message"
        for content in item.get("content", [])
        if content.get("type") in {"output_text", "text"} and isinstance(content.get("text"), str)
    ).strip()
