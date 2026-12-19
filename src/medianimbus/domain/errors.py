"""Typed errors that map onto Problem JSON responses."""

from __future__ import annotations


class MediaNimbusError(Exception):
    """Base error. ``status`` and ``code`` feed the API's Problem JSON."""

    status = 400
    code = "invalid_request"
    retryable = False

    def __init__(self, message: str, *, code: str | None = None):
        super().__init__(message)
        if code:
            self.code = code


class InvalidRequest(MediaNimbusError):
    status = 400
    code = "invalid_request"


class Unauthenticated(MediaNimbusError):
    status = 401
    code = "unauthenticated"


class NotFound(MediaNimbusError):
    """Missing, or owned by someone else (the API never says which)."""

    status = 404
    code = "not_found"


class Conflict(MediaNimbusError):
    status = 409
    code = "conflict"


class PreconditionFailed(MediaNimbusError):
    status = 412
    code = "precondition_failed"


class TooLarge(MediaNimbusError):
    status = 413
    code = "limit_exceeded"


class UnsupportedMedia(MediaNimbusError):
    status = 422
    code = "unsupported_media"


class QuotaExceeded(MediaNimbusError):
    status = 429
    code = "quota_exceeded"
    retryable = True


class TemporarilyUnavailable(MediaNimbusError):
    status = 503
    code = "temporarily_unavailable"
    retryable = True


class FencedOut(MediaNimbusError):
    """An attempt lost its lease or was superseded; it must not write results."""

    status = 409
    code = "fenced_out"
