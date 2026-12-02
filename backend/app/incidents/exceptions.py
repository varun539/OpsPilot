"""Exceptions for OpsPilot incident management."""


class IncidentError(Exception):
    """Base class for incident-management failures."""


class IncidentNotFoundError(IncidentError):
    """Raised when an incident cannot be found."""


class TicketNotFoundError(IncidentError):
    """Raised when a ticket cannot be found."""


class InvestigationNotFoundError(IncidentError):
    """Raised when an investigation cannot be found."""


class ApprovalNotFoundError(IncidentError):
    """Raised when an approval record cannot be found."""


class ResolutionNotFoundError(IncidentError):
    """Raised when a resolution record cannot be found."""


class InvalidStateTransitionError(IncidentError):
    """Raised when a lifecycle transition is not allowed."""


class InvalidInputError(IncidentError):
    """Raised when input data is invalid."""


class DuplicateRecordError(IncidentError):
    """Raised when a unique constraint is violated."""


class MissingTenantContextError(IncidentError):
    """Raised when a tenant-scoped operation has no verified tenant context.

    Raised *before* any SQL or transaction is started. Messages are fixed and
    never include the rejected value.
    """


class TenantSchemaNotReadyError(IncidentError):
    """Raised when the required tenant-ownership migration is not applied."""


class TenantBoundaryError(IncidentError):
    """Raised when a write would cross a tenant ownership boundary."""


class UnknownTenantError(IncidentError):
    """Raised when a write references a tenant absent from the registry."""


class ImmutableFieldError(IncidentError):
    """Raised when a write attempts to change an immutable ownership field."""


class DatabaseWriteError(IncidentError):
    """Raised for database write failures that are not tenant-specific."""
