"""PIOLET route: turns one customer message into the replies to send."""

from __future__ import annotations

import logging
import re
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.common.errors import IntegrationError
from app.common.logging import log_event
from app.inbox.handler import Reply
from app.inbox.models import InboundMessage, OutboundMessage, Route
from app.piolet import messages, orders
from app.piolet.agent import (
    AgentGaveUp,
    AskCustomer,
    ClaimedOrderChange,
    NotEnoughStock,
    OrderAgent,
    PlainReply,
    QuoteReady,
)
from app.piolet.intents import CancelIntent, ConfirmIntent, detect_intent
from app.piolet.models import Product
from app.speech.transcriber import Transcriber
from app.whatsapp.client import WhatsAppClient

logger = logging.getLogger(__name__)

HISTORY_MESSAGES = 6


class PioletAssistant:
    def __init__(
        self,
        agent: OrderAgent,
        whatsapp: WhatsAppClient,
        transcriber: Transcriber,
        quote_valid_for: timedelta | None = None,
    ) -> None:
        self._agent = agent
        self._whatsapp = whatsapp
        self._transcriber = transcriber
        self._quote_valid_for = quote_valid_for

    def prepare(self, inbound: InboundMessage) -> None:
        if inbound.message_type != "audio" or inbound.transcript or not inbound.media_id:
            return
        try:
            audio = self._whatsapp.download_media(inbound.media_id)
            inbound.transcript = self._transcriber.transcribe(audio, inbound.media_mime_type)
        except IntegrationError as exc:
            # The customer is asked to type instead; nothing to retry.
            inbound.error_type = f"speech:{type(exc).__name__}"
            log_event(
                logger,
                logging.WARNING,
                "piolet.voice_failed",
                wamid=inbound.wamid,
                service=exc.service,
                error_type=type(exc).__name__,
            )

    def handle(self, session: Session, inbound: InboundMessage) -> list[Reply]:
        text, prefix = self._message_text(inbound)
        if text is None:
            body = (
                messages.VOICE_FAILED_MESSAGE
                if inbound.message_type == "audio"
                else messages.UNSUPPORTED_MESSAGE
            )
            return [Reply(body=body)]
        return [Reply(body=prefix + self._answer(session, inbound, text))]

    # -----------------------------------------------------------------------------------

    @staticmethod
    def _message_text(inbound: InboundMessage) -> tuple[str | None, str]:
        if inbound.message_type == "text" and inbound.text and inbound.text.strip():
            return inbound.text.strip(), ""
        if inbound.message_type == "audio" and inbound.transcript:
            return inbound.transcript, messages.heard_prefix(inbound.transcript)
        return None, ""

    def _answer(self, session: Session, inbound: InboundMessage, text: str) -> str:
        phone = inbound.from_phone
        open_quote = orders.active_quote(session, phone)
        intent = detect_intent(
            text,
            awaiting_confirmation=open_quote is not None
            and _last_reply_asks_to_confirm(session, phone, open_quote.number),
        )

        if isinstance(intent, ConfirmIntent):
            outcome = orders.confirm_quote(
                session, phone, intent.quote_number, valid_for=self._quote_valid_for
            )
            log_event(
                logger, logging.INFO, "piolet.confirm", phone=phone, status=type(outcome).__name__
            )
            if isinstance(outcome, orders.Confirmed):
                return messages.confirmed_message(outcome)
            if isinstance(outcome, orders.AlreadyConfirmed):
                return messages.already_confirmed_message(outcome)
            return messages.confirm_problem_message(outcome)

        if isinstance(intent, CancelIntent):
            cancelled = orders.cancel_active_quote(session, phone)
            log_event(
                logger,
                logging.INFO,
                "piolet.cancel",
                phone=phone,
                quote_number=cancelled.number if cancelled else None,
            )
            return messages.cancelled_message(cancelled)

        catalogue = list(session.scalars(select(Product).order_by(Product.ref)))
        agent_outcome = self._agent.run(
            session,
            customer_phone=phone,
            message=text,
            history=_history(session, phone, before_id=inbound.id),
            catalogue=catalogue,
            current_quote=open_quote,
        )
        log_event(
            logger,
            logging.INFO,
            "piolet.agent.outcome",
            phone=phone,
            status=type(agent_outcome).__name__,
            reason=agent_outcome.reason if isinstance(agent_outcome, AgentGaveUp) else None,
        )

        match agent_outcome:
            case QuoteReady(created=created):
                products = {p.ref: p for p in catalogue}
                return messages.quote_message(created.quote, created.replaced_number, products)
            case AskCustomer(question=question):
                return question
            case PlainReply(text=reply):
                return reply
            case NotEnoughStock(shortage=shortage):
                return messages.stock_problem_message(shortage)
            case ClaimedOrderChange(open_quote_number=number):
                return messages.how_to_order_message(number)
        return messages.GAVE_UP_MESSAGE


_QUOTE_HEADER = re.compile(r"^Quote (\d+)", re.MULTILINE)


def _last_reply_asks_to_confirm(session: Session, phone: str, quote_number: int) -> bool:
    """Whether the last message sent to the customer asked them to confirm
    this quote. Only then does a plain "yes" confirm it; after a question
    such as "large-format or compact?", "yes" is just an answer."""
    body = session.scalar(
        select(OutboundMessage.body)
        .where(OutboundMessage.to_phone == phone, OutboundMessage.route == Route.PIOLET)
        .order_by(OutboundMessage.id.desc())
        .limit(1)
    )
    return bool(body) and f"I confirm quote {quote_number}." in (body or "")


def _history_text(body: str) -> str:
    """Assistant messages as the model sees them in the history.

    Quotes and confirmations are replaced by a one-line note. The open quote
    is already in the system prompt, and a full quote in the history invites
    a small model to imitate it in prose instead of calling create_quote.
    """
    if "Total to pay" not in body:
        return body
    if "Your order is confirmed!" in body:
        return "[order confirmed]"
    header = _QUOTE_HEADER.search(body)
    return f"[quote {header.group(1)} sent to the customer]" if header else "[quote sent]"


def _history(session: Session, phone: str, before_id: int) -> list[dict[str, str]]:
    """The last few messages of the thread, oldest first, as chat turns."""
    inbound = session.execute(
        select(
            InboundMessage.id,
            InboundMessage.received_at,
            InboundMessage.text,
            InboundMessage.transcript,
        )
        .where(
            InboundMessage.from_phone == phone,
            InboundMessage.route == Route.PIOLET,
            InboundMessage.id < before_id,
        )
        .order_by(InboundMessage.id.desc())
        .limit(HISTORY_MESSAGES)
    ).all()
    outbound = session.execute(
        select(OutboundMessage.created_at, OutboundMessage.body)
        .where(
            OutboundMessage.to_phone == phone,
            OutboundMessage.route == Route.PIOLET,
            OutboundMessage.body.is_not(None),
        )
        .order_by(OutboundMessage.id.desc())
        .limit(HISTORY_MESSAGES)
    ).all()
    turns = [(row.received_at, "user", row.transcript or row.text or "") for row in inbound]
    turns += [(row.created_at, "assistant", _history_text(row.body or "")) for row in outbound]
    turns.sort(key=lambda turn: turn[0])
    return [
        {"role": role, "content": content}
        for _, role, content in turns[-HISTORY_MESSAGES:]
        if content
    ]
