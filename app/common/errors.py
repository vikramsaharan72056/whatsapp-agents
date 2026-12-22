"""Error classes shared by every outbound integration.

Callers decide what to do from the class alone:

* ``TransientError`` - the same call may succeed later (timeouts, 429, 5xx).
  Retried with backoff; after the last attempt it surfaces as a failure.
* ``PermanentError`` - retrying cannot help (4xx, invalid input, missing
  configuration). Never retried.
"""

from __future__ import annotations


class IntegrationError(Exception):
    """Base class for failures talking to another system."""

    def __init__(self, service: str, message: str, *, status_code: int | None = None) -> None:
        super().__init__(f"{service}: {message}")
        self.service = service
        self.status_code = status_code


class TransientError(IntegrationError):
    pass


class PermanentError(IntegrationError):
    pass


def classify_http_status(service: str, status_code: int, message: str) -> IntegrationError:
    """Map an HTTP status to the matching error class."""
    if status_code == 429 or status_code >= 500:
        return TransientError(service, message, status_code=status_code)
    return PermanentError(service, message, status_code=status_code)
