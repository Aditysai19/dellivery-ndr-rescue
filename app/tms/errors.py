"""TMS error types.

`ambiguous=True` means the request may have been applied by the TMS even though
we did not get a clean success (timeout, 5xx, broken 200 body). Callers must
read the shipment to find out before retrying a write.
"""

from __future__ import annotations


class TmsError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        retryable: bool = False,
        ambiguous: bool = False,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.retryable = retryable
        self.ambiguous = ambiguous
        self.retry_after = retry_after


class TmsTransportError(TmsError):
    """Timeout or connection error. Outcome of a write is unknown."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="TRANSPORT", retryable=True, ambiguous=True)


class TmsServerError(TmsError):
    """5xx response. Outcome of a write is unknown."""


class TmsProtocolError(TmsError):
    """200 response whose body was not JSON we understand."""

    def __init__(self, message: str, *, status_code: int | None = 200) -> None:
        super().__init__(
            message, status_code=status_code, code="BAD_RESPONSE", retryable=True, ambiguous=True
        )


class TmsRateLimited(TmsError):
    """429 that persisted after honoring Retry-After. The request was not processed."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(
            message,
            status_code=429,
            code="RATE_LIMITED",
            retryable=True,
            ambiguous=False,
            retry_after=retry_after,
        )


class TmsValidationError(TmsError):
    """4xx business-rule rejection (SUNDAY, BAD_DATE, BAD_PINCODE, ...). Never applied."""


class TmsNotFoundError(TmsError):
    """404 NOT_FOUND. Never applied."""


class TmsAuthError(TmsError):
    """401/403 bad or missing key. Never applied."""
