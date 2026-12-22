"""Structured JSON logging that never writes personal data.

Log calls pass an ``event`` name plus fields. Only fields on the allow-list are
written; everything else is dropped. Phone numbers are masked to their last
four digits. Message bodies, transcripts and file contents are never logged.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any

ALLOWED_FIELDS = frozenset(
    {
        "event",
        "wamid",
        "message_type",
        "route",
        "status",
        "reason",
        "inbound_id",
        "outbound_id",
        "quote_id",
        "quote_number",
        "reservation_id",
        "product_ref",
        "tool",
        "round",
        "duration_ms",
        "attempt",
        "status_code",
        "service",
        "error_type",
        "phone",
        "prescription_id",
        "delivery_id",
        "count",
        "transport",
        # inbox.recovered counters
        "unknown",
        "reprocessed",
        "gave_up",
        "resent",
    }
)


def mask_phone(phone: str | None) -> str:
    """Keep the last four digits, which is enough to tell test numbers apart."""
    if not phone:
        return ""
    digits = "".join(ch for ch in phone if ch.isdigit())
    return f"***{digits[-4:]}" if len(digits) > 4 else "***"


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
        }
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            for key, value in fields.items():
                if key not in ALLOWED_FIELDS:
                    continue
                payload[key] = mask_phone(str(value)) if key == "phone" else value
        else:
            payload["event"] = record.getMessage()
        if record.exc_info and record.exc_info[0] is not None:
            # Type only: exception messages can carry request bodies.
            payload["error_type"] = record.exc_info[0].__name__
        return json.dumps(payload, default=str)


def configure_logging(level: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    # httpx logs full URLs at INFO, including media IDs and tokens in query strings.
    logging.getLogger("httpx").setLevel(logging.WARNING)


def log_event(logger: logging.Logger, level: int, event: str, **fields: Any) -> None:
    logger.log(level, event, extra={"fields": {"event": event, **fields}})
