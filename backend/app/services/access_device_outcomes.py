"""Provider attempt and device outcome contracts shared by command participants."""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from app.modules.access_devices.base import AccessDeviceEntity
from app.modules.gate.base import CommandDelivery, GateState


class DeviceOutcome(StrEnum):
    VERIFIED = "verified"
    ALREADY_SATISFIED = "already_satisfied"
    SCHEDULED_SKIP = "scheduled_skip"
    PENDING = "pending"
    ACCEPTED = "accepted"
    UNVERIFIED = "unverified"
    NOT_SENT = "not_sent"
    REJECTED = "rejected"
    UNCERTAIN = "uncertain"

    @property
    def needs_attention(self) -> bool:
        return self in {self.UNVERIFIED, self.NOT_SENT, self.REJECTED, self.UNCERTAIN}


def recorded_delivery(state: str, accepted: bool | None) -> CommandDelivery:
    if state == "rejected":
        return CommandDelivery.REJECTED
    if accepted is True:
        return CommandDelivery.ACCEPTED
    if state == "not_sent" or accepted is False:
        return CommandDelivery.NOT_SENT
    return CommandDelivery.UNKNOWN


def device_outcome(
    delivery: str, *, verified: bool, reason_code: str | None = None,
    pending: bool = False, overdue: bool = False,
) -> DeviceOutcome:
    """Interpret evidence only. Never infer a schedule or an attempt from free text."""
    if delivery == "rejected":
        return DeviceOutcome.REJECTED
    if verified:
        return DeviceOutcome.ALREADY_SATISFIED if delivery == "not_sent" else DeviceOutcome.VERIFIED
    if delivery == "not_sent":
        return DeviceOutcome.SCHEDULED_SKIP if reason_code == "outside_schedule" else DeviceOutcome.NOT_SENT
    if delivery == "accepted":
        return DeviceOutcome.UNVERIFIED if overdue else DeviceOutcome.ACCEPTED
    return DeviceOutcome.PENDING if pending else DeviceOutcome.UNCERTAIN


def gate_outcome(delivery: str, *, mechanically_confirmed: bool, admission_verified: bool) -> DeviceOutcome:
    # The designated entry can be verified while a different gate target still needs review.
    return device_outcome(delivery, verified=mechanically_confirmed or (delivery == "not_sent" and admission_verified))


@dataclass(frozen=True)
class AccessDeviceProviderAttempt:
    provider: str
    attempt: int = 1
    accepted: bool = False
    unavailable: bool = False
    detail: str | None = None
    state: str | None = None
    verified: bool = False
    confirmation_failed: bool = False
    delivery: CommandDelivery | None = None


@dataclass(frozen=True)
class AccessDeviceOperationResult:
    device: AccessDeviceEntity
    action: str
    accepted: bool
    state: GateState
    detail: str | None = None
    primary_provider: str | None = None
    used_provider: str | None = None
    failover_used: bool = False
    attempts: list[AccessDeviceProviderAttempt] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    delivery: CommandDelivery | None = None

    def __post_init__(self) -> None:
        if self.delivery is None:
            object.__setattr__(
                self,
                "delivery",
                CommandDelivery.ACCEPTED if self.accepted else CommandDelivery.REJECTED,
            )

    @property
    def requires_reconciliation(self) -> bool:
        if "requires_reconciliation" in self.metadata:
            return bool(self.metadata["requires_reconciliation"])
        return self.delivery == CommandDelivery.UNKNOWN or (self.accepted and not self.verified)

    @property
    def verified(self) -> bool:
        return bool(self.metadata.get("verified")) or any(
            attempt.verified for attempt in self.attempts
        )

    @property
    def classification(self) -> DeviceOutcome:
        return device_outcome(str(self.delivery), verified=self.verified, reason_code=self.metadata.get("reason_code"))

    def as_payload(self) -> dict[str, Any]:
        return {
            "entity_id": self.device.key,
            "device_key": self.device.key,
            "name": self.device.name,
            "kind": self.device.kind,
            "action": self.action,
            "accepted": self.accepted,
            "state": self.state.value,
            "detail": self.detail,
            "primary_provider": self.primary_provider,
            "used_provider": self.used_provider,
            "failover_used": self.failover_used,
            "verified": self.verified,
            "delivery": self.delivery,
            "requires_reconciliation": self.requires_reconciliation,
            "attempts": [attempt.__dict__ for attempt in self.attempts],
            "metadata": self.metadata,
        }
