"""Typed application errors.

Every failure that reaches an API client is rendered through the shared
envelope in section 11.1 of the PRD: a stable code, a safe message, a
retryability flag, a request id and optional field errors. No stack traces,
paths, model output or secrets are ever included.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping


class ConfigError(RuntimeError):
    """Invalid or unsafe local configuration. Resolved by the operator."""


class NotFoundError(Exception):
    """A page-level 404."""


@dataclass
class ApiError(Exception):
    status_code: int
    code: str
    message: str
    retryable: bool = False
    field_errors: Mapping[str, str] | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    details: Mapping[str, object] | None = None

    def __post_init__(self) -> None:
        super().__init__(self.message)


# Stable error codes from PRD section 13.2.
VALIDATION_ERROR = "VALIDATION_ERROR"
STALE_RECORD = "STALE_RECORD"
INVALID_TRANSITION = "INVALID_TRANSITION"
SUBMISSION_CONFLICT = "SUBMISSION_CONFLICT"
SUBMISSION_UNAVAILABLE = "SUBMISSION_UNAVAILABLE"
AUTH_REQUIRED = "AUTH_REQUIRED"
SESSION_EXPIRED = "SESSION_EXPIRED"
NOT_FOUND = "NOT_FOUND"
REQUEST_NOT_ALLOWED = "REQUEST_NOT_ALLOWED"
RATE_LIMITED = "RATE_LIMITED"
STORAGE_BUSY = "STORAGE_BUSY"
STORAGE_UNAVAILABLE = "STORAGE_UNAVAILABLE"
INTERNAL_ERROR = "INTERNAL_ERROR"
MODEL_UNAVAILABLE = "MODEL_UNAVAILABLE"
MODEL_MISSING = "MODEL_MISSING"
EMBEDDING_INCOMPATIBLE = "EMBEDDING_INCOMPATIBLE"
MODEL_BUSY = "MODEL_BUSY"
MODEL_TIMEOUT = "MODEL_TIMEOUT"
MODEL_OUTPUT_INVALID = "MODEL_OUTPUT_INVALID"
CONVERSATION_BUSY = "CONVERSATION_BUSY"
KNOWLEDGE_CHANGED = "KNOWLEDGE_CHANGED"
SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"
MESSAGE_CONFLICT = "MESSAGE_CONFLICT"
DUPLICATE_DOCUMENT = "DUPLICATE_DOCUMENT"
PENDING_VERSION_EXISTS = "PENDING_VERSION_EXISTS"
FILE_TOO_LARGE = "FILE_TOO_LARGE"
REQUEST_TOO_LARGE = "REQUEST_TOO_LARGE"
UNSUPPORTED_FILE = "UNSUPPORTED_FILE"
EXTRACTION_FAILED = "EXTRACTION_FAILED"
DOCUMENT_LIMIT_EXCEEDED = "DOCUMENT_LIMIT_EXCEEDED"
CAPACITY_REACHED = "CAPACITY_REACHED"


def validation_error(field_errors: Mapping[str, str], message: str = "Check the highlighted fields.") -> ApiError:
    return ApiError(422, VALIDATION_ERROR, message, field_errors=dict(field_errors))


def not_found(message: str = "Not found.") -> ApiError:
    return ApiError(404, NOT_FOUND, message)


def auth_required(message: str = "Sign in to continue.") -> ApiError:
    return ApiError(401, AUTH_REQUIRED, message)


def session_expired(message: str = "Your session has expired. Please start again.") -> ApiError:
    return ApiError(401, SESSION_EXPIRED, message)


def stale_record() -> ApiError:
    return ApiError(
        409,
        STALE_RECORD,
        "Another tab changed this record. Reload the current state before trying again.",
    )


def invalid_transition(message: str = "That action is not available in the current state.") -> ApiError:
    return ApiError(409, INVALID_TRANSITION, message)


def request_not_allowed(message: str = "This request was rejected.") -> ApiError:
    return ApiError(403, REQUEST_NOT_ALLOWED, message)
