"""Domain-level exceptions. These are framework-independent in spirit and are
translated to HTTP only at the API boundary."""

from __future__ import annotations


class DomainError(Exception):
    status_code = 400
    code = "DOMAIN_ERROR"

    def __init__(self, message: str, *, code: str | None = None, details=None):
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        self.details = details or {}

    def as_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "details": self.details}


class ValidationError(DomainError):
    status_code = 400
    code = "VALIDATION_ERROR"


class NotFoundError(DomainError):
    status_code = 404
    code = "NOT_FOUND"


class ConflictError(DomainError):
    status_code = 409
    code = "CONFLICT"


class SafetyViolationError(DomainError):
    """An operation would violate a hard safety invariant."""

    status_code = 409
    code = "SAFETY_VIOLATION"


class CommandRejectedError(DomainError):
    status_code = 409
    code = "COMMAND_REJECTED"


class ControllerError(DomainError):
    status_code = 409
    code = "CONTROLLER_ERROR"


class ConcurrencyError(DomainError):
    status_code = 409
    code = "CONCURRENCY_CONFLICT"
