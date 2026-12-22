"""Sentry setup with a scrub that removes personal data before anything
leaves the process.

Customer messages, transcripts, phone numbers and (for the doctor route)
medical documents must never reach a third-party error tracker. The scrub
works on keys (drop the values of known personal fields) and on patterns
(phone numbers and e-mail addresses inside free text, such as exception
messages). The contract is locked by ``tests/test_sentry_scrub.py``.
"""

from __future__ import annotations

import re
from typing import Any

import sentry_sdk

REDACTED = "[REDACTED]"

SENSITIVE_KEYS = frozenset(
    {
        "authorization",
        "cookie",
        "x-hub-signature-256",
        "access_token",
        "token",
        "app_secret",
        "verify_token",
        "hub.verify_token",
        "from",
        "from_phone",
        "to",
        "to_phone",
        "phone",
        "wa_id",
        "customer_phone",
        "body",
        "text",
        "transcript",
        "caption",
        "content",
        "message",
        "messages",
        "filename",
        "media_filename",
        "document_path",
        "name",
        "profile",
    }
)

_PHONE = re.compile(r"\+?\d[\d\s().-]{7,}\d")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def scrub_text(value: str) -> str:
    return _EMAIL.sub(REDACTED, _PHONE.sub(REDACTED, value))


def _scrub(value: Any, depth: int = 0) -> Any:
    if depth > 12:
        return REDACTED
    if isinstance(value, dict):
        return {
            key: REDACTED if str(key).lower() in SENSITIVE_KEYS else _scrub(item, depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_scrub(item, depth + 1) for item in value]
    if isinstance(value, str):
        return scrub_text(value)
    return value


def before_send(event: dict[str, Any], _hint: dict[str, Any]) -> dict[str, Any]:
    request = event.get("request")
    if isinstance(request, dict):
        request.pop("data", None)  # raw webhook bodies: always personal
        request.pop("query_string", None)
        request.pop("cookies", None)
    for exception in (event.get("exception") or {}).get("values", []) or []:
        if isinstance(exception.get("value"), str):
            exception["value"] = scrub_text(exception["value"])
        for frame in (exception.get("stacktrace") or {}).get("frames", []) or []:
            frame.pop("vars", None)  # local variables hold message bodies
    if isinstance(event.get("message"), str):
        event["message"] = scrub_text(event["message"])
    for key in ("request", "extra", "contexts", "breadcrumbs", "tags", "user"):
        if key in event:
            event[key] = _scrub(event[key])
    return event


def init_sentry(dsn: str, environment: str, release: str) -> None:
    if not dsn:
        return
    sentry_sdk.init(
        dsn=dsn,
        environment=environment,
        release=release or None,
        # Collect nothing personal at the source; before_send is the second line.
        data_collection={
            "user_info": False,
            "http_bodies": [],
            "stack_frame_variables": False,
            "database_query_data": False,
        },
        max_request_body_size="never",
        before_send=before_send,  # type: ignore[arg-type]
        traces_sample_rate=0.0,
    )
