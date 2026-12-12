"""Notification recipient selection and discovery, independent of delivery."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sqlalchemy import select

from app.core.logging import get_logger
from app.models import Person
from app.modules.home_assistant.client import HomeAssistantClient
from app.modules.notifications.apprise_urls import normalize_apprise_url, split_apprise_urls
from app.modules.notifications.base import NotificationDeliveryError
from app.services.integration_settings import apprise_revision
from app.services.notification_recipient_binding import recipient_binding_error
from app.services.settings import RuntimeConfig
from app.services.workflow_session import SessionFactory
from app.services.workflows.context import normalize_string_list
from app.services.workflows.execution_contracts import NotificationPlanItem

logger = get_logger(__name__)


class NotificationRecipients:
    def __init__(
        self, *, sessions: SessionFactory, clients: Callable[[], HomeAssistantClient]
    ) -> None:
        self.sessions = sessions
        self.clients = clients

    async def remove_overlapping_destinations(
        self, plan: list[NotificationPlanItem], config: RuntimeConfig, *, covered_mobile: str | None = None,
    ) -> None:
        """Specific rules come first. Expand an all-target action only for a partial overlap."""
        seen = {"home_assistant_mobile:" + covered_mobile} if covered_mobile else set()
        covered: set[str] = set()
        for item in plan:
            action = item.get("action")
            if item["state"] != "pending" or not action:
                continue
            channel = action["type"]
            all_targets = action["target_mode"] == "all"
            if channel in covered:
                item["state"], item["reason"] = "skipped", "destination_already_covered"
                continue
            if all_targets:
                covered.add(channel)
                if channel == "in_app":
                    continue
                prefixes = ("home_assistant_tts:",) if channel == "voice" else ("home_assistant_mobile:", "apprise:")
                if not any(target.startswith(prefixes) for target in seen):
                    continue
                if channel == "voice":
                    targets = ["home_assistant_tts:" + target for target in await self.select_voice_targets(config, action)]
                else:
                    targets = [f"apprise:{index}" for index, _ in self.select_apprise_targets(config.apprise_urls, action)]
                    targets.extend("home_assistant_mobile:" + target for target in await self.select_home_assistant_mobile_targets(config, action))
                    if any(target.startswith("apprise:") for target in targets):
                        action["apprise_revision"] = apprise_revision(config.apprise_urls)
            else:
                targets = action["target_ids"]
            remaining = []
            for target in targets:
                key = ("home_assistant_tts:" + (config.home_assistant_default_media_player or "default")
                       if target == "home_assistant_tts:default" else target)
                if key not in seen:
                    seen.add(key)
                    remaining.append(target)
            if remaining:
                action.update(target_mode="selected", target_ids=remaining)
            else:
                item["state"], item["reason"] = "skipped", "destination_already_covered"

    def select_apprise_targets(self, configured: str, action: dict[str, Any]) -> list[tuple[int, str]]:
        if reason := recipient_binding_error(action, configured):
            raise NotificationDeliveryError(reason, delivery="not_sent")
        urls = [normalize_apprise_url(url) for url in split_apprise_urls(configured)]
        if action.get("target_mode", "all") == "all":
            return list(enumerate(urls))
        return [(int(value.removeprefix("apprise:")), urls[int(value.removeprefix("apprise:"))])
                for value in action.get("target_ids", []) if value.startswith("apprise:")]

    async def select_home_assistant_mobile_targets(
        self, config: RuntimeConfig, action: dict[str, Any]
    ) -> list[str]:
        if reason := recipient_binding_error(action, config.apprise_urls):
            raise NotificationDeliveryError(reason, delivery="not_sent")
        target_mode = str(action.get("target_mode") or "all")
        endpoint_ids = normalize_string_list(action.get("target_ids"), allow_scalar=False)
        if target_mode == "all":
            return await self.all_home_assistant_mobile_targets(config)

        targets: list[str] = []
        for endpoint_id in endpoint_ids:
            if not endpoint_id.startswith("home_assistant_mobile:"):
                continue
            target = endpoint_id.split(":", 1)[1]
            if target and target != "*":
                if not target.startswith("notify.mobile_app_"):
                    raise NotificationDeliveryError(
                        "Home Assistant mobile targets must be notify.mobile_app_* services."
                    )
                targets.append(target)
        return list(dict.fromkeys(targets))

    async def select_voice_targets(
        self, config: RuntimeConfig, action: dict[str, Any]
    ) -> list[str]:
        if reason := recipient_binding_error(action, config.apprise_urls):
            raise NotificationDeliveryError(reason, delivery="not_sent")
        target_mode = str(action.get("target_mode") or "all")
        endpoint_ids = normalize_string_list(action.get("target_ids"), allow_scalar=False)
        if target_mode == "all":
            targets = await self.all_media_player_targets(config)
            if targets:
                return targets
            return (
                [config.home_assistant_default_media_player]
                if config.home_assistant_default_media_player
                else []
            )

        selected_targets: list[str] = []
        for endpoint_id in endpoint_ids:
            if not endpoint_id.startswith("home_assistant_tts:"):
                continue
            target = endpoint_id.split(":", 1)[1]
            if target == "default":
                target = config.home_assistant_default_media_player
            if target and target != "*":
                selected_targets.append(target)
        return selected_targets

    async def voice_endpoint_catalog(self, config: RuntimeConfig) -> list[dict[str, Any]]:
        endpoints: list[dict[str, Any]] = []
        targets = await self.all_media_player_targets(config)
        if targets:
            endpoints.append(
                {
                    "id": "home_assistant_tts:*",
                    "provider": "Home Assistant",
                    "label": "All media players",
                    "detail": f"{len(targets)} media_player entities",
                }
            )
            endpoints.extend(
                {
                    "id": f"home_assistant_tts:{target}",
                    "provider": "Home Assistant",
                    "label": target.split(".", 1)[-1].replace("_", " ").title(),
                    "detail": target,
                }
                for target in targets
            )
        elif config.home_assistant_default_media_player:
            endpoints.append(
                {
                    "id": f"home_assistant_tts:{config.home_assistant_default_media_player}",
                    "provider": "Home Assistant",
                    "label": "Default media player",
                    "detail": config.home_assistant_default_media_player,
                }
            )
        return endpoints

    async def home_assistant_mobile_endpoint_catalog(
        self, config: RuntimeConfig
    ) -> list[dict[str, Any]]:
        person_labels = await self.home_assistant_mobile_person_labels()
        targets = await self._mobile_targets(config, list(person_labels))
        if not targets:
            return []

        endpoints: list[dict[str, Any]] = [
            {
                "id": "home_assistant_mobile:*",
                "provider": "Home Assistant",
                "label": "All Home Assistant mobile apps",
                "detail": f"{len(targets)} notify.mobile_app services",
            }
        ]
        for target in targets:
            endpoints.append(
                {
                    "id": f"home_assistant_mobile:{target}",
                    "provider": "Home Assistant",
                    "label": person_labels.get(target)
                    or target.split(".", 1)[-1].replace("_", " ").title(),
                    "detail": target,
                }
            )
        return endpoints

    async def home_assistant_mobile_person_labels(self) -> dict[str, str]:
        target = Person.home_assistant_mobile_app_notify_service
        async with self.sessions() as session:
            rows = await session.execute(select(target, Person.display_name)
                .where(target.is_not(None)).order_by(target, Person.id))
            return {service: label for service, label in rows if service}

    async def all_home_assistant_mobile_targets(self, config: RuntimeConfig) -> list[str]:
        return await self._mobile_targets(config, list(await self.home_assistant_mobile_person_labels()))

    async def _mobile_targets(self, config: RuntimeConfig, configured_targets: list[str]) -> list[str]:
        if not (config.home_assistant_url and config.home_assistant_token):
            return configured_targets
        try:
            services = await self.clients().list_services()
        except Exception as exc:  # noqa: BLE001 - unavailable discovery retains only configured recipients.
            logger.debug("notification_mobile_app_discovery_failed", extra={"error": str(exc)})
            return configured_targets
        discovered_targets = sorted(
            service.service_id
            for service in services
            if service.service_id.startswith("notify.mobile_app_")
        )
        return list(dict.fromkeys([*configured_targets, *discovered_targets]))

    async def all_media_player_targets(self, config: RuntimeConfig) -> list[str]:
        if not (config.home_assistant_url and config.home_assistant_token):
            return []
        try:
            states = await self.clients().list_states()
        except Exception as exc:  # noqa: BLE001 - unavailable discovery retains only configured recipients.
            logger.debug("notification_media_player_discovery_failed", extra={"error": str(exc)})
            return []
        return sorted(
            state.entity_id for state in states if state.entity_id.startswith("media_player.")
        )
