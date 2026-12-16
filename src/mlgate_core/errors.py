"""Domain exceptions for ``mlgate_core``."""


class MlgateError(Exception):
    """Base exception for all domain errors in ``mlgate_core``."""


class PermissionDeniedError(MlgateError):
    """Raised when an actor lacks required role or account status."""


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
