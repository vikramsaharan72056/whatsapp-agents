"""Inbox: record webhook messages once, process them, send replies once.

Flow for one message (each numbered step is its own transaction):

1. ``record``: insert ``inbound_message``. The unique ``wamid`` makes a
   redelivered webhook a no-op. The webhook answers 200 straight after.
2. ``process`` (background): mark PROCESSING; run the route's ``prepare``
   (downloads, transcription; no DB writes).
3. Run the route's ``handle`` and insert one ``outbound_message`` per reply,
   in the same transaction as the business changes (quote, reservation,
   delivery record). Either both are saved or neither is.
4. Claim each pending outbound row (``pending -> sending``), send it, record
   the result.

Recovery (``recover``, run periodically): a webhook redelivery is a no-op,
so nothing else would ever pick up a message whose instance died. The sweep
re-enters any message stuck in RECEIVED or PROCESSING at the first unfinished
step: if outbound rows already exist, ``handle`` is not run again, so a retry
cannot create a second quote or a second reservation. It also resends rows
that failed with a retryable error and marks rows stuck in ``sending`` as
``unknown`` (see ``app.inbox.models``).

Delivery guarantee: a reply is sent at most once. A send whose outcome is
unknown (timeout after the request left, crash mid-send) is recorded as
``unknown`` and not resent automatically; the alternative, resending, would
make duplicates possible, which matters most for prescriptions.

Messages from the same sender are processed one at a time, in arrival order,
across instances (a Postgres advisory lock; a thread lock on SQLite).
"""

from __future__ import annotations

import hashlib
import logging
import threading
from collections import defaultdict
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

import sentry_sdk
from sqlalchemy import Engine, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.common.errors import DeliveryUnknown, IntegrationError, PermanentError, TransientError
from app.common.logging import log_event
from app.db import Database, as_utc, utcnow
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

# Inbound statuses that still need work. FAILED is final: the sender has had
# the apology message, and processing it again could double a business action.
_OPEN_INBOUND = (InboundStatus.RECEIVED, InboundStatus.PROCESSING)


def _advisory_key(phone: str) -> int:
    digest = hashlib.sha256(f"sender:{phone}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


class SenderLocks:
    """One lock per sender, so two messages from the same person never run at
    the same time (the second sees the quote the first created).

    On Postgres the lock is a session advisory lock, so it holds across
    instances and across overlapping Cloud Run revisions during a deploy. It
    is taken on its own autocommit connection, so no transaction stays open
    while the LLM is thinking; if the instance dies, Postgres drops the lock
    with the connection. On SQLite (local runs, tests: one process) a thread
    lock is enough.
    """

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._guard = threading.Lock()
        self._local: dict[str, threading.Lock] = defaultdict(threading.Lock)

    @contextmanager
    def hold(self, phone: str, *, blocking: bool = True) -> Generator[bool]:
        """Yields True with the lock held, or False when ``blocking`` is
        False and someone else holds it."""
        with self._guard:
            local = self._local[phone]
        if not local.acquire(blocking=blocking):
            yield False
            return
        try:
            if self._engine.dialect.name != "postgresql":
                yield True
                return
            key = _advisory_key(phone)
            with self._engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                if blocking:
                    conn.execute(select(func.pg_advisory_lock(key)))
                elif not conn.execute(select(func.pg_try_advisory_lock(key))).scalar():
                    yield False
                    return
                try:
                    yield True
                finally:
                    conn.execute(select(func.pg_advisory_unlock(key)))
        finally:
            local.release()


class Inbox:
    def __init__(
        self,
        db: Database,
        whatsapp: WhatsAppClient,
        routes: Mapping[str, Route],
        handlers: Mapping[Route, RouteHandler],
        fallback_reply: Mapping[Route, str] | None = None,
        *,
        stale_after: timedelta = timedelta(minutes=2),
        max_attempts: int = 3,
    ) -> None:
        self._db = db
        self._whatsapp = whatsapp
        self._routes = routes  # business phone_number_id -> route
        self._handlers = handlers
        self._fallback_reply = fallback_reply or {}
        self._locks = SenderLocks(db.engine)
        self._stale_after = stale_after
        self._max_attempts = max_attempts
        # Each conversation in progress can hold two pooled connections (its
        # sender lock and a unit of work). Capping concurrency to fit the pool
        # makes extra messages wait their turn here, instead of timing out on
        # the pool and failing.
        self.max_concurrent = self.max_concurrent_for(db.max_connections)
        self._slots = threading.BoundedSemaphore(self.max_concurrent)

    @staticmethod
    def max_concurrent_for(pool_connections: int) -> int:
        """Conversations one instance runs at once: two connections each, and
        two kept free for the webhook and health checks."""
        return max(1, (pool_connections - 2) // 2)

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

    def process(self, inbound_id: int, *, blocking: bool = True) -> bool:
        """Process one message under its sender's lock, within the instance's
        concurrency cap. Returns False when ``blocking`` is False and the sender
        or every slot is busy (the caller tries later)."""
        with self._db.session() as session:
            inbound = session.get(InboundMessage, inbound_id)
            if inbound is None or inbound.status not in _OPEN_INBOUND:
                return True
            phone = inbound.from_phone

        if not self._slots.acquire(blocking=blocking):
            return False
        try:
            with self._locks.hold(phone, blocking=blocking) as held:
                if not held:
                    return False
                try:
                    self._process_locked(inbound_id)
                except Exception as exc:  # noqa: BLE001 - background task boundary: report, never lose
                    self._fail(inbound_id, exc)
            return True
        finally:
            self._slots.release()

    def _process_locked(self, inbound_id: int) -> None:
        with self._db.session() as session:
            inbound = session.get(InboundMessage, inbound_id)
            if inbound is None or inbound.status not in _OPEN_INBOUND:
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
            existing = session.scalars(
                select(OutboundMessage).where(OutboundMessage.idempotency_key == key)
            ).first()
            if existing is not None:
                self._requeue_existing(existing, inbound)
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

    @staticmethod
    def _requeue_existing(existing: OutboundMessage, inbound: InboundMessage) -> None:
        """A keyed reply (a prescription) that is asked for again. Never sent
        twice, but if the earlier attempt did not go through it is sent now,
        attached to this message, instead of being reported as sent."""
        if existing.status in (OutboundStatus.PENDING, OutboundStatus.FAILED):
            existing.status = OutboundStatus.PENDING
            existing.inbound_id = inbound.id
            existing.error_type = None
            event = "inbox.reply_requeued"
        else:
            event = "inbox.reply_deduplicated"
        log_event(
            logger,
            logging.WARNING,
            event,
            inbound_id=inbound.id,
            outbound_id=existing.id,
            status=existing.status,
        )

    def _send_pending(self, inbound_id: int) -> bool:
        with self._db.session() as session:
            pending = list(
                session.scalars(
                    select(OutboundMessage.id)
                    .where(OutboundMessage.inbound_id == inbound_id)
                    .order_by(OutboundMessage.id)
                )
            )
        all_sent = True
        for outbound_id in pending:
            all_sent = self._send_one(outbound_id) and all_sent
        return all_sent

    def _claim(self, outbound_id: int) -> OutboundMessage | None:
        """``pending -> sending``, atomically. Only the worker whose UPDATE
        matched sends the row."""
        with self._db.session() as session:
            claimed = session.execute(
                update(OutboundMessage)
                .where(
                    OutboundMessage.id == outbound_id,
                    OutboundMessage.status == OutboundStatus.PENDING,
                )
                .values(
                    status=OutboundStatus.SENDING,
                    attempts=OutboundMessage.attempts + 1,
                    last_attempt_at=utcnow(),
                )
            )
            if claimed.rowcount != 1:  # type: ignore[attr-defined]
                return None
            return session.get(OutboundMessage, outbound_id)

    def _send_one(self, outbound_id: int) -> bool:
        """Send one row. True when it is (or already was) sent."""
        outbound = self._claim(outbound_id)
        if outbound is None:
            with self._db.session() as session:
                return (
                    session.scalar(
                        select(OutboundMessage.status).where(OutboundMessage.id == outbound_id)
                    )
                    == OutboundStatus.SENT
                )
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
            status = (
                OutboundStatus.UNKNOWN
                if isinstance(exc, DeliveryUnknown)
                else OutboundStatus.FAILED
            )
            self._set_status(outbound.id, status, error_type=type(exc).__name__)
            log_event(
                logger,
                logging.ERROR,
                "outbox.send_failed",
                outbound_id=outbound.id,
                service=exc.service,
                status_code=exc.status_code,
                error_type=type(exc).__name__,
                status=status,
            )
            return False

        self._set_status(outbound.id, OutboundStatus.SENT, provider_id=provider_id)
        log_event(
            logger,
            logging.INFO,
            "outbox.sent",
            outbound_id=outbound.id,
            message_type=outbound.kind,
            phone=outbound.to_phone,
        )
        return True

    def _set_status(
        self,
        outbound_id: int,
        status: OutboundStatus,
        *,
        error_type: str | None = None,
        provider_id: str | None = None,
    ) -> None:
        with self._db.session() as session:
            row = session.get(OutboundMessage, outbound_id)
            if row is None:
                return
            row.status = status
            row.error_type = error_type
            if status is OutboundStatus.SENT:
                row.provider_message_id = provider_id
                row.sent_at = utcnow()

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

    # -- recovery --------------------------------------------------------------------

    def recover(self, now: datetime | None = None) -> dict[str, int]:
        """One recovery sweep. Safe to run on several instances at once: every
        step is guarded by the sender lock or a conditional UPDATE."""
        now = now or utcnow()
        stale = now - self._stale_after
        counts = {"unknown": 0, "reprocessed": 0, "gave_up": 0, "resent": 0}

        # 1. A row left in "sending" (instance died mid-send): the provider may
        #    or may not have it. Never resent; flagged for a person.
        with self._db.session() as session:
            stuck = session.execute(
                update(OutboundMessage)
                .where(
                    OutboundMessage.status == OutboundStatus.SENDING,
                    OutboundMessage.last_attempt_at < stale,
                )
                .values(status=OutboundStatus.UNKNOWN, error_type="interrupted")
            )
            counts["unknown"] = stuck.rowcount  # type: ignore[attr-defined]

        # 2. Messages never finished. Skipped while their sender is busy.
        with self._db.session() as session:
            open_messages = list(
                session.execute(
                    select(InboundMessage.id, InboundMessage.attempts, InboundMessage.received_at)
                    .where(InboundMessage.status.in_(_OPEN_INBOUND))
                    .order_by(InboundMessage.id)
                )
            )
        for inbound_id, attempts, received_at in open_messages:
            if as_utc(received_at) >= stale:
                continue
            if attempts >= self._max_attempts:
                self._fail(inbound_id, RuntimeError("gave up after repeated attempts"))
                counts["gave_up"] += 1
            elif self.process(inbound_id, blocking=False):
                counts["reprocessed"] += 1

        # 3. Sends that failed with a retryable error.
        with self._db.session() as session:
            retryable = list(
                session.scalars(
                    select(OutboundMessage.id).where(
                        OutboundMessage.status == OutboundStatus.FAILED,
                        OutboundMessage.error_type == TransientError.__name__,
                        OutboundMessage.attempts < self._max_attempts,
                        OutboundMessage.last_attempt_at < stale,
                    )
                )
            )
        for outbound_id in retryable:
            with self._db.session() as session:
                rearmed = session.execute(
                    update(OutboundMessage)
                    .where(
                        OutboundMessage.id == outbound_id,
                        OutboundMessage.status == OutboundStatus.FAILED,
                    )
                    .values(status=OutboundStatus.PENDING)
                )
            if rearmed.rowcount == 1 and self._send_one(outbound_id):  # type: ignore[attr-defined]
                counts["resent"] += 1

        if any(counts.values()):
            log_event(logger, logging.INFO, "inbox.recovered", **counts)
        return counts


def _has_outbound(session: Session, inbound_id: int) -> bool:
    return (
        session.scalar(
            select(OutboundMessage.id).where(OutboundMessage.inbound_id == inbound_id).limit(1)
        )
        is not None
    )
