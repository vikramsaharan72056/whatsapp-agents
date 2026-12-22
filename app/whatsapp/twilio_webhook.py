"""Twilio endpoints, mounted only with WHATSAPP_TRANSPORT=twilio.

POST /twilio/webhook               Incoming message. Verifies the signature,
                                   records the message, answers at once with an
                                   empty TwiML response (replies are sent through
                                   the API, not in this response) and processes
                                   in the background, like the Meta webhook.
GET  /twilio/media/{token}/{name}  The document Twilio is asked to send, behind
                                   a signed link that expires (see MediaLinks).
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response
from fastapi.responses import FileResponse

from app.common.logging import log_event
from app.container import Container
from app.whatsapp.twilio import is_valid_signature, parse_form, parse_incoming_message

logger = logging.getLogger(__name__)

WEBHOOK_PATH = "/twilio/webhook"
EMPTY_TWIML = '<?xml version="1.0" encoding="UTF-8"?><Response></Response>'


def build_twilio_router(container: Container) -> APIRouter:
    router = APIRouter()
    settings = container.settings
    media_links = container.media_links
    webhook_url = settings.public_base_url.rstrip("/") + WEBHOOK_PATH

    @router.post(WEBHOOK_PATH)
    async def receive(request: Request, background: BackgroundTasks) -> Response:
        raw = await request.body()
        try:
            params = parse_form(raw)
        except UnicodeDecodeError:
            params = []
        if not is_valid_signature(
            settings.twilio_auth_token.get_secret_value(),
            webhook_url,
            params,
            request.headers.get("X-Twilio-Signature"),
        ):
            log_event(logger, logging.WARNING, "webhook.bad_signature", transport="twilio")
            raise HTTPException(status_code=401, detail="invalid signature")

        message = parse_incoming_message(params)
        if message is None:
            log_event(logger, logging.INFO, "webhook.no_message", transport="twilio")
        else:
            for inbound_id in container.inbox.record([message]):
                background.add_task(container.inbox.process, inbound_id)
        return Response(content=EMPTY_TWIML, media_type="text/xml")

    @router.get(f"{media_links.PATH if media_links else '/twilio/media'}/{{token}}/{{filename}}")
    def media(token: str, filename: str) -> FileResponse:
        path = media_links.resolve(token, filename) if media_links else None
        if path is None:
            raise HTTPException(status_code=404, detail="not found")
        return FileResponse(path, media_type="application/pdf", filename=path.name)

    return router
