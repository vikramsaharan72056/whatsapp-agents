"""Inbound and outbound WhatsApp messages.

``InboundMessage.wamid`` is unique: WhatsApp delivers webhooks at least once,
so the same message can arrive several times. The unique key turns every
repeat into a no-op.

``OutboundMessage.idempotency_key`` is unique for the same reason in the
other direction: one row per reply (or prescription), whatever triggered it.

Outbound life cycle::

    pending --claim--> sending --ok--> sent
                          |--definite failure--> failed --retry--> pending
                          '--outcome unknown---> unknown   (never resent automatically)

A row is claimed with a conditional UPDATE (``pending -> sending``), so two
workers can never send the same row. ``unknown`` covers a timeout after the
request left and a crash between the API call and recording the result:
WhatsApp has no idempotency key, so resending could deliver twice.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, utcnow


class Route(StrEnum):
    PIOLET = "piolet"
    DOCTOR = "doctor"


class InboundStatus(StrEnum):
    RECEIVED = "received"
    PROCESSING = "processing"
    DONE = "done"
    FAILED = "failed"
    IGNORED = "ignored"


class OutboundStatus(StrEnum):
    PENDING = "pending"
    SENDING = "sending"
    SENT = "sent"
    FAILED = "failed"
    UNKNOWN = "unknown"


class InboundMessage(Base):
    __tablename__ = "inbound_message"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    wamid: Mapped[str] = mapped_column(String(128), unique=True)
    route: Mapped[str] = mapped_column(String(16), index=True)
    business_phone_number_id: Mapped[str] = mapped_column(String(64))
    from_phone: Mapped[str] = mapped_column(String(32), index=True)
    message_type: Mapped[str] = mapped_column(String(16))
    text: Mapped[str | None] = mapped_column(Text)
    media_id: Mapped[str | None] = mapped_column(String(128))
    media_mime_type: Mapped[str | None] = mapped_column(String(128))
    media_filename: Mapped[str | None] = mapped_column(String(256))
    transcript: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default=InboundStatus.RECEIVED, index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error_type: Mapped[str | None] = mapped_column(String(128))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OutboundMessage(Base):
    __tablename__ = "outbound_message"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(200), unique=True)
    inbound_id: Mapped[int | None] = mapped_column(ForeignKey("inbound_message.id"))
    route: Mapped[str] = mapped_column(String(16))
    business_phone_number_id: Mapped[str] = mapped_column(String(64))
    to_phone: Mapped[str] = mapped_column(String(32), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # "text" | "document"
    body: Mapped[str | None] = mapped_column(Text)
    document_path: Mapped[str | None] = mapped_column(String(512))
    provider_message_id: Mapped[str | None] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16), default=OutboundStatus.PENDING, index=True)
    error_type: Mapped[str | None] = mapped_column(String(128))
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
