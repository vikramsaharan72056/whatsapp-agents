"""WhatsApp webhook endpoints.

GET  /webhook  Meta's one-time subscription check (verify token + challenge).
POST /webhook  Message delivery. Verifies the signature, records new
               messages, answers 200 at once and processes in the background.
               Meta retries anything that is not a fast 2xx.
"""

from __future__ import annotations

import hmac
import json
import logging

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request, Response
from pydantic import ValidationError

from app.common.logging import log_event
from app.config import WhatsAppTransport
from app.container import Container
from app.whatsapp.payload import parse_incoming_messages
from app.whatsapp.signature import is_valid_signature

logger = logging.getLogger(__name__)


def build_router(container: Container) -> APIRouter:
    router = APIRouter()
    settings = container.settings

    @router.get("/webhook")
    def verify_subscription(
        mode: str = Query("", alias="hub.mode"),
        token: str = Query("", alias="hub.verify_token"),
        challenge: str = Query("", alias="hub.challenge"),
    ) -> Response:
        expected = settings.whatsapp_verify_token.get_secret_value()
        if mode == "subscribe" and expected and hmac.compare_digest(token, expected):
            return Response(content=challenge, media_type="text/plain")
        raise HTTPException(status_code=403, detail="verification failed")

    @router.post("/webhook")
    async def receive(request: Request, background: BackgroundTasks) -> dict[str, str]:
        raw = await request.body()
        secret = settings.whatsapp_app_secret.get_secret_value()
        # With the Meta transport the secret is mandatory (checked at startup),
        # so an unsigned request is always rejected there. Console mode accepts
        # unsigned requests only when no secret is configured.
        if (
            secret or settings.whatsapp_transport is WhatsAppTransport.META
        ) and not is_valid_signature(secret, raw, request.headers.get("X-Hub-Signature-256")):
            log_event(logger, logging.WARNING, "webhook.bad_signature")
            raise HTTPException(status_code=401, detail="invalid signature")

        try:
            messages = parse_incoming_messages(json.loads(raw))
        except (ValueError, ValidationError):
            # A malformed body will not improve on redelivery: acknowledge it.
            log_event(logger, logging.WARNING, "webhook.unparseable_payload")
            return {"status": "ignored"}

        for inbound_id in container.inbox.record(messages):
            background.add_task(container.inbox.process, inbound_id)
        return {"status": "ok"}

    return router
