"""Parsing of WhatsApp Cloud API webhook payloads.

Only the parts this service uses are modelled. Unknown fields are ignored so a
new field from Meta does not break parsing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore")


class _Text(_Model):
    body: str


class _Media(_Model):
    id: str
    mime_type: str | None = None
    filename: str | None = None
    caption: str | None = None


class _Message(_Model):
    from_: str = Field(alias="from")
    id: str
    timestamp: str | None = None
    type: str
    text: _Text | None = None
    audio: _Media | None = None
    voice: _Media | None = None
    document: _Media | None = None


class _Metadata(_Model):
    phone_number_id: str
    display_phone_number: str | None = None


class _Value(_Model):
    metadata: _Metadata
    messages: list[_Message] = []


class _Change(_Model):
    field: str
    value: _Value


class _Entry(_Model):
    changes: list[_Change] = []


class WebhookPayload(_Model):
    object: str
    entry: list[_Entry] = []


@dataclass(frozen=True)
class IncomingMessage:
    """One customer message, flattened from the webhook envelope."""

    wamid: str
    business_phone_number_id: str
    from_phone: str
    message_type: str  # "text" | "audio" | "document" | anything else Meta sends
    text: str | None
    media_id: str | None
    media_mime_type: str | None
    media_filename: str | None
    sent_at: datetime | None


def parse_incoming_messages(raw: dict[str, Any]) -> list[IncomingMessage]:
    """Return the customer messages in a webhook. Delivery and read receipts
    (``statuses``) carry no message and are skipped."""
    payload = WebhookPayload.model_validate(raw)
    result: list[IncomingMessage] = []
    for entry in payload.entry:
        for change in entry.changes:
            if change.field != "messages":
                continue
            for msg in change.value.messages:
                media = msg.audio or msg.voice or msg.document
                text = msg.text.body if msg.text else (media.caption if media else None)
                message_type = "audio" if msg.type == "voice" else msg.type
                result.append(
                    IncomingMessage(
                        wamid=msg.id,
                        business_phone_number_id=change.value.metadata.phone_number_id,
                        from_phone=msg.from_,
                        message_type=message_type,
                        text=text,
                        media_id=media.id if media else None,
                        media_mime_type=media.mime_type if media else None,
                        media_filename=media.filename if media else None,
                        sent_at=_parse_timestamp(msg.timestamp),
                    )
                )
    return result


def _parse_timestamp(value: str | None) -> datetime | None:
    if not value or not value.isdigit():
        return None
    return datetime.fromtimestamp(int(value), UTC)
