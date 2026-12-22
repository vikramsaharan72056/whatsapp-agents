"""Error classes shared by every outbound integration.

Callers decide what to do from the class alone:

* ``TransientError`` - the same call may succeed later (timeouts, 429, 5xx).
  Retried with backoff; after the last attempt it surfaces as a failure.
* ``PermanentError`` - retrying cannot help (4xx, invalid input, missing
  configuration). Never retried.
* ``DeliveryUnknown`` - a send whose outcome cannot be known: the request may
  have reached the provider before the connection failed (read timeout,
  dropped connection). Never retried automatically, because WhatsApp has no
  idempotency key and a retry could deliver the message twice.
"""

from __future__ import annotations

import httpx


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


class DeliveryUnknown(IntegrationError):
    pass


def transport_error(service: str, exc: Exception, *, idempotent: bool) -> IntegrationError:
    """Classify a network failure. For a non-idempotent call (sending a
    message), only failures where the request certainly never left (no
    connection) are retryable; anything later is ``DeliveryUnknown``."""
    message = f"network error: {type(exc).__name__}"
    not_sent = isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout | httpx.PoolTimeout)
    if idempotent or not_sent:
        return TransientError(service, message)
    return DeliveryUnknown(service, message)


def classify_http_status(service: str, status_code: int, message: str) -> IntegrationError:
    """Map an HTTP status to the matching error class."""
    if status_code == 429 or status_code >= 500:
        return TransientError(service, message, status_code=status_code)
    return PermanentError(service, message, status_code=status_code)
