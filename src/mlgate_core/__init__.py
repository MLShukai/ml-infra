"""Core domain logic for ``ml-gate``, decoupled from Discord and external I/O."""

from mlgate_core.errors import (
    ConflictError,
    ExternalServiceError,
    MlgateError,
    NotFoundError,
    PermissionDeniedError,
    StateError,
    TailscaleInvitePendingError,
    ValidationError,
)
from mlgate_core.machines import (
    ExtraPoolDef,
    FlavorDef,
    GpuTypeDef,
    MachinesConfig,
    NodeDef,
    normalize_mac,
    parse_machines_data,
)
from mlgate_core.types import UNSET, Actor, CoreConfig, DiscordMessage, Notification

__all__ = [
    "Actor",
    "ConflictError",
    "CoreConfig",
    "DiscordMessage",
    "ExternalServiceError",
    "ExtraPoolDef",
    "FlavorDef",
    "GpuTypeDef",
    "MachinesConfig",
    "MlgateError",
    "NodeDef",
    "NotFoundError",
    "Notification",
    "PermissionDeniedError",
    "StateError",
    "TailscaleInvitePendingError",
    "UNSET",
    "ValidationError",
    "normalize_mac",
    "parse_machines_data",
]
