"""Verification of Meta's ``X-Hub-Signature-256`` webhook header."""

from __future__ import annotations

import hashlib
import hmac

SIGNATURE_PREFIX = "sha256="


def compute_signature(app_secret: str, raw_body: bytes) -> str:
    digest = hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return f"{SIGNATURE_PREFIX}{digest}"


def is_valid_signature(app_secret: str, raw_body: bytes, header_value: str | None) -> bool:
    """HMAC-SHA256 of the raw body with the app secret, compared in constant time.

    The check runs on the exact bytes received; parsing and re-serialising the
    JSON first would change them and break the comparison.
    """
    if not app_secret or not header_value or not header_value.startswith(SIGNATURE_PREFIX):
        return False
    expected = compute_signature(app_secret, raw_body)
    return hmac.compare_digest(expected, header_value)
