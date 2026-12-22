"""Inbox: record webhook messages once, process them, send replies once.

Flow for one message (each numbered step is its own transaction):

1. ``record``: insert ``inbound_message``. The unique ``wamid`` makes a
   redelivered webhook a no-op. The webhook answers 200 straight after.
2. ``process`` (background): mark PROCESSING; run the route's ``prepare``
   (downloads, transcription; no DB writes).
3. Run the route's ``handle`` and insert one ``outbound_message`` per reply,
   in the same transaction as the business changes (quote, reservation,
   delivery record). Either both are saved or neither is.
4. Send each pending outbound row and record the provider's message ID.

A retry after a crash re-enters at the first unfinished step: if outbound rows
already exist for the message, ``handle`` is not run again, so a retry cannot
create a second quote or a second reservation.

Messages from the same sender are processed one at a time, in arrival order.
"""

from __future__ import annotations

import logging
import threading
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path

import sentry_sdk
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.common.errors import IntegrationError, PermanentError
from app.common.logging import log_event
from app.db import Database, utcnow
from app.inbox.handler import Reply, RouteHandler
from app.inbox.models import (
    InboundMessage,
    InboundStatus,
    OutboundMessage,
    OutboundStatus,
    Route,
)
from app.whatsapp.client import WhatsAppClient
from app.whatsapp.payload import IncomingMessage

logger = logging.getLogger(__name__)


class SenderLocks:
    """One lock per sender, so two messages from the same person never run at
    the same time (the second sees the quote the first created). Single
    process only; see the README for the multi-instance version."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = defaultdict(threading.Lock)

    def for_sender(self, phone: str) -> threading.Lock:
        with self._guard:
            return self._locks[phone]


class Inbox:
    def __init__(
        self,
        db: Database,
        whatsapp: WhatsAppClient,
        routes: Mapping[str, Route],
        handlers: Mapping[Route, RouteHandler],
        fallback_reply: Mapping[Route, str] | None = None,
    ) -> None:
        self._db = db
        self._whatsapp = whatsapp
        self._routes = routes  # business phone_number_id -> route
        self._handlers = handlers
        self._fallback_reply = fallback_reply or {}
        self._locks = SenderLocks()

    # -- step 1 ----------------------------------------------------------------------

    def record(self, messages: list[IncomingMessage]) -> list[int]:
        """Store new messages; return the IDs to process. Duplicates and
        messages to numbers this service does not answer are skipped."""
        new_ids: list[int] = []
        for message in messages:
            route = self._routes.get(message.business_phone_number_id)
            if route is None:
                log_event(
                    logger,
                    logging.WARNING,
                    "inbox.unknown_business_number",
                    wamid=message.wamid,
                    reason="no route for phone_number_id",
                )
                continue
            inbound_id = self._insert(message, route)
            if inbound_id is None:
                log_event(logger, logging.INFO, "inbox.duplicate", wamid=message.wamid)
                continue
            log_event(
                logger,
                logging.INFO,
                "inbox.recorded",
                wamid=message.wamid,
                inbound_id=inbound_id,
                route=route,
                message_type=message.message_type,
                phone=message.from_phone,
            )
            new_ids.append(inbound_id)
        return new_ids

    def _insert(self, message: IncomingMessage, route: Route) -> int | None:
        try:
            with self._db.session() as session:
                row = InboundMessage(
                    wamid=message.wamid,
                    route=route,
                    business_phone_number_id=message.business_phone_number_id,
                    from_phone=message.from_phone,
                    message_type=message.message_type,
                    text=message.text,
                    media_id=message.media_id,
                    media_mime_type=message.media_mime_type,
                    media_filename=message.media_filename,
                    sent_at=message.sent_at,
                )
                session.add(row)
                session.flush()
                return row.id
        except IntegrityError:
            return None

    # -- steps 2-4 -------------------------------------------------------------------

    def process(self, inbound_id: int) -> None:
        with self._db.session() as session:
            inbound = session.get(InboundMessage, inbound_id)
            if inbound is None or inbound.status in (InboundStatus.DONE, InboundStatus.IGNORED):
                return
            phone = inbound.from_phone

        with self._locks.for_sender(phone):
            try:
                self._process_locked(inbound_id)
            except Exception as exc:  # noqa: BLE001 - background task boundary: report, never lose
                self._fail(inbound_id, exc)

    def _process_locked(self, inbound_id: int) -> None:
        with self._db.session() as session:
            inbound = session.get(InboundMessage, inbound_id)
            if inbound is None or inbound.status in (InboundStatus.DONE, InboundStatus.IGNORED):
                return
            inbound.status = InboundStatus.PROCESSING
            inbound.attempts += 1
            already_handled = _has_outbound(session, inbound_id)
        handler = self._handlers[Route(inbound.route)]

        if not already_handled:
            handler.prepare(inbound)  # detached copy; changes are merged below
            with self._db.session() as session:
                inbound = session.merge(inbound)
                replies = handler.handle(session, inbound)
                self._queue_replies(session, inbound, replies)

        sent_ok = self._send_pending(inbound_id)
        with self._db.session() as session:
            row = session.get(InboundMessage, inbound_id)
            if row is not None:
                row.status = InboundStatus.DONE if sent_ok else InboundStatus.FAILED
                row.processed_at = utcnow()
        log_event(
            logger,
            logging.INFO,
            "inbox.processed",
            inbound_id=inbound_id,
            status="done" if sent_ok else "send_failed",
        )

    def _queue_replies(
        self, session: Session, inbound: InboundMessage, replies: list[Reply]
    ) -> None:
        for index, reply in enumerate(replies):
            key = reply.dedupe_key or f"inbound:{inbound.id}:{index}"
            exists = session.scalar(
                select(OutboundMessage.id).where(OutboundMessage.idempotency_key == key)
            )
            if exists is not None:
                log_event(
                    logger,
                    logging.WARNING,
                    "inbox.reply_deduplicated",
                    inbound_id=inbound.id,
                    outbound_id=exists,
                )
                continue
            session.add(
                OutboundMessage(
                    idempotency_key=key,
                    inbound_id=inbound.id,
                    route=inbound.route,
                    business_phone_number_id=inbound.business_phone_number_id,
                    to_phone=inbound.from_phone,
                    kind="document" if reply.document else "text",
                    body=reply.body,
                    document_path=str(reply.document) if reply.document else None,
                )
            )

    def _send_pending(self, inbound_id: int) -> bool:
        with self._db.session() as session:
            pending = list(
                session.scalars(
                    select(OutboundMessage)
                    .where(
                        OutboundMessage.inbound_id == inbound_id,
                        OutboundMessage.status != OutboundStatus.SENT,
                    )
                    .order_by(OutboundMessage.id)
                )
            )
        all_sent = True
        for outbound in pending:
            all_sent = self._send_one(outbound) and all_sent
        return all_sent

    def _send_one(self, outbound: OutboundMessage) -> bool:
        try:
            if outbound.kind == "document" and outbound.document_path:
                path = Path(outbound.document_path)
                provider_id = self._whatsapp.send_document(
                    outbound.business_phone_number_id,
                    outbound.to_phone,
                    path,
                    filename=path.name,
                    caption=outbound.body,
                )
            else:
                provider_id = self._whatsapp.send_text(
                    outbound.business_phone_number_id, outbound.to_phone, outbound.body or ""
                )
        except IntegrationError as exc:
            sentry_sdk.capture_exception(exc)
            with self._db.session() as session:
                row = session.get(OutboundMessage, outbound.id)
                if row is not None:
                    row.status = OutboundStatus.FAILED
                    row.error_type = type(exc).__name__
            log_event(
                logger,
                logging.ERROR,
                "outbox.send_failed",
                outbound_id=outbound.id,
                service=exc.service,
                status_code=exc.status_code,
                error_type=type(exc).__name__,
            )
            return False

        with self._db.session() as session:
            row = session.get(OutboundMessage, outbound.id)
            if row is not None:
                row.status = OutboundStatus.SENT
                row.provider_message_id = provider_id
                row.sent_at = utcnow()
        log_event(
            logger,
            logging.INFO,
            "outbox.sent",
            outbound_id=outbound.id,
            message_type=outbound.kind,
            phone=outbound.to_phone,
        )
        return True

    def _fail(self, inbound_id: int, exc: Exception) -> None:
        """Record the failure, report it, and tell the sender something went wrong
        (once per message)."""
        sentry_sdk.capture_exception(exc)
        log_event(
            logger,
            logging.ERROR,
            "inbox.process_failed",
            inbound_id=inbound_id,
            error_type=type(exc).__name__,
            reason="permanent" if isinstance(exc, PermanentError) else "unexpected",
        )
        with self._db.session() as session:
            inbound = session.get(InboundMessage, inbound_id)
            if inbound is None:
                return
            inbound.status = InboundStatus.FAILED
            inbound.error_type = type(exc).__name__
            fallback = self._fallback_reply.get(Route(inbound.route))
            if fallback is None or _has_outbound(session, inbound_id):
                return
            self._queue_replies(session, inbound, [Reply(body=fallback)])
        self._send_pending(inbound_id)


def _has_outbound(session: Session, inbound_id: int) -> bool:
    return (
        session.scalar(
            select(OutboundMessage.id).where(OutboundMessage.inbound_id == inbound_id).limit(1)
        )
        is not None
    )
