"""Domain exceptions for ``mlgate_core``."""


class MlgateError(Exception):
    """Base exception for all domain errors in ``mlgate_core``."""


class PermissionDeniedError(MlgateError):
    """Raised when an actor lacks required role or account status."""


class TailscaleInvitePendingError(PermissionDeniedError):
    """Raised when a registered user invokes a command before joining the Tailnet."""

    def __init__(
        self,
        message: str,
        *,
        username: str,
        discord_id: str,
        ts_email: str,
        alert_notified: bool = False,
    ) -> None:
        super().__init__(message)
        self.username = username
        self.discord_id = discord_id
        self.ts_email = ts_email
        self.alert_notified = alert_notified


class ValidationError(MlgateError):
    """Raised when user-supplied input fails domain validation."""


class NotFoundError(MlgateError):
    """Raised when a requested domain entity does not exist."""


class ConflictError(MlgateError):
    """Raised when an operation conflicts with existing domain state."""


class StateError(MlgateError):
    """Raised when an entity is in an invalid state for the requested action."""


class ExternalServiceError(MlgateError):
    """Raised when an external service port operation fails."""
