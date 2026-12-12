from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.confirmations import require_confirmed_action
from app.api.dependencies import admin_user, current_user
from app.db.session import get_db_session
from app.models import User
from app.services.access_devices import get_access_device_service
from app.services.mutation_context import MutationError


def _edit_error(exc: LookupError | ValueError) -> HTTPException:
    code = 403 if isinstance(exc, MutationError) else 404 if isinstance(exc, LookupError) else 400
    return HTTPException(status_code=code, detail=str(exc))


router = APIRouter()


class AccessDeviceRequest(BaseModel):
    key: str = Field(min_length=1, max_length=120)
    kind: Literal["gate", "garage_door"]
    name: str = Field(min_length=1, max_length=160)
    enabled: bool = True
    schedule_id: str | None = None
    open_for_access: bool = True
    sort_order: int = 0
    confirmation_token: str | None = Field(default=None, max_length=160)


class AccessDevicePatchRequest(BaseModel):
    key: str | None = Field(default=None, min_length=1, max_length=120)
    kind: Literal["gate", "garage_door"] | None = None
    name: str | None = Field(default=None, min_length=1, max_length=160)
    enabled: bool | None = None
    schedule_id: str | None = None
    open_for_access: bool | None = None
    sort_order: int | None = None
    confirmation_token: str | None = Field(default=None, max_length=160)


class ProviderBindingRequest(BaseModel):
    external_id: str = Field(default="", max_length=255)
    enabled: bool = True
    config: dict[str, Any] = Field(default_factory=dict)
    confirmation_token: str | None = Field(default=None, max_length=160)


class AccessDeviceDeleteRequest(BaseModel):
    confirmation_token: str | None = Field(default=None, max_length=160)


@router.get("")
async def list_access_devices(
    _: Annotated[User, Depends(current_user)],
    kind: Annotated[Literal["gate", "garage_door"] | None, Query()] = None,
) -> list[dict[str, Any]]:
    service = get_access_device_service()
    devices = await service.list_devices(kind=kind)
    eligibility = await service.device_eligibility(devices)
    return [{**serialize_access_device(device), **eligibility[device.key]} for device in devices]


@router.post("")
async def create_access_device(
    request: AccessDeviceRequest,
    user: Annotated[User, Depends(admin_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    payload = request.model_dump(
        mode="json", exclude={"confirmation_token"}, exclude_none=True, exclude_unset=True
    )
    await require_confirmed_action(
        session,
        user=user,
        action="access_device.create",
        payload=payload,
        confirmation_token=request.confirmation_token,
    )
    try:
        device = await get_access_device_service().create_device(payload, user=user)
    except (LookupError, ValueError) as exc:
        raise _edit_error(exc) from exc
    return serialize_access_device(device)


@router.patch("/{device_id}")
async def update_access_device(
    device_id: str,
    request: AccessDevicePatchRequest,
    user: Annotated[User, Depends(admin_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    payload = request.model_dump(
        mode="json",
        exclude={"confirmation_token"},
        exclude_none=True,
        exclude_unset=True,
    )
    confirmation_payload = {**payload, "device_id": device_id}
    await require_confirmed_action(
        session,
        user=user,
        action="access_device.update",
        payload=confirmation_payload,
        confirmation_token=request.confirmation_token,
    )
    try:
        device = await get_access_device_service().update_device(device_id, payload, user=user)
    except (LookupError, ValueError) as exc:
        raise _edit_error(exc) from exc
    return serialize_access_device(device)


@router.delete("/{device_id}")
async def delete_access_device(
    device_id: str,
    user: Annotated[User, Depends(admin_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    request: Annotated[AccessDeviceDeleteRequest | None, Body()] = None,
) -> dict[str, bool]:
    await require_confirmed_action(
        session,
        user=user,
        action="access_device.delete",
        payload={"device_id": device_id},
        confirmation_token=request.confirmation_token if request else None,
    )
    try:
        await get_access_device_service().delete_device(device_id, user=user)
    except (LookupError, ValueError) as exc:
        raise _edit_error(exc) from exc
    return {"ok": True}


@router.put("/{device_id}/bindings/{provider}")
async def upsert_access_device_binding(
    device_id: str,
    provider: str,
    request: ProviderBindingRequest,
    user: Annotated[User, Depends(admin_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    payload = request.model_dump(
        mode="json", exclude={"confirmation_token"}, exclude_none=True, exclude_unset=True
    )
    await require_confirmed_action(
        session,
        user=user,
        action="access_device.binding.update",
        payload={**payload, "device_id": device_id, "provider": provider},
        confirmation_token=request.confirmation_token,
    )
    try:
        device = await get_access_device_service().upsert_binding(device_id, provider, payload, user=user)
    except (LookupError, ValueError) as exc:
        raise _edit_error(exc) from exc
    return serialize_access_device(device)


@router.get("/status")
async def access_device_status(
    _: Annotated[User, Depends(current_user)], refresh: bool = False
) -> dict[str, Any]:
    return await get_access_device_service().status(refresh=refresh)


def serialize_access_device(device) -> dict[str, Any]:
    return {
        "id": device.key,
        "key": device.key,
        "kind": device.kind,
        "name": device.name,
        "enabled": device.enabled,
        "schedule_id": device.schedule_id,
        "open_for_access": device.open_for_access,
        "sort_order": device.sort_order,
        "bindings": [
            {
                "provider": binding.provider,
                "external_id": binding.external_id,
                "enabled": binding.enabled,
                "config": binding.config,
            }
            for binding in device.bindings.values()
        ],
    }
