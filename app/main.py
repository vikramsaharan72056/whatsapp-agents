"""FastAPI application."""

from __future__ import annotations

import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import sentry_sdk
from fastapi import FastAPI, HTTPException, Query
from sqlalchemy import select, text

from app.common.logging import configure_logging, log_event
from app.common.sentry import init_sentry
from app.config import Settings, WhatsAppTransport, get_settings
from app.container import Container, build_container
from app.inbox.models import OutboundMessage
from app.whatsapp.twilio_webhook import build_twilio_router
from app.whatsapp.webhook import build_router

logger = logging.getLogger(__name__)


def _recovery_loop(container: Container, interval: float, stop: threading.Event) -> None:
    """Sweep for abandoned messages and failed sends until stopped. Runs on
    every instance; the sweep is safe to run concurrently (see Inbox.recover)."""
    while not stop.wait(interval):
        try:
            container.inbox.recover()
        except Exception as exc:  # noqa: BLE001 - keep the loop alive; report
            sentry_sdk.capture_exception(exc)
            log_event(logger, logging.ERROR, "inbox.recover_failed", error_type=type(exc).__name__)


def create_app(settings: Settings | None = None, container: Container | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    init_sentry(settings.sentry_dsn.get_secret_value(), settings.app_env, settings.git_sha)
    container = container or build_container(settings)
    interval = settings.recovery_interval_seconds

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        stop = threading.Event()
        worker = None
        if interval > 0:
            worker = threading.Thread(
                target=_recovery_loop, args=(container, interval, stop), daemon=True
            )
            worker.start()
        try:
            yield
        finally:
            stop.set()
            if worker is not None:
                worker.join(timeout=5)

    app = FastAPI(
        title="WhatsApp agents",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.container = container
    if settings.whatsapp_transport is WhatsAppTransport.TWILIO:
        # Only the Twilio webhook is exposed: the Meta one would accept
        # requests signed with a secret this deployment does not use.
        app.include_router(build_twilio_router(container))
    else:
        app.include_router(build_router(container))

    @app.get("/health")
    def health() -> dict[str, str]:
        with container.db.session() as session:
            session.execute(text("SELECT 1"))
        return {"status": "ok"}

    @app.get("/version")
    def version() -> dict[str, str]:
        return {"git_sha": settings.git_sha or "local", "build_time": settings.build_time}

    if settings.whatsapp_transport is WhatsAppTransport.CONSOLE:
        # Local-only view of what would have been sent; never exposed with the
        # real WhatsApp transport.
        @app.get("/dev/outbox")
        def outbox(phone: str, after_id: int = Query(0, ge=0)) -> list[dict[str, object]]:
            if not phone:
                raise HTTPException(status_code=400, detail="phone is required")
            with container.db.session() as session:
                rows = session.scalars(
                    select(OutboundMessage)
                    .where(OutboundMessage.to_phone == phone, OutboundMessage.id > after_id)
                    .order_by(OutboundMessage.id)
                )
                return [
                    {
                        "id": row.id,
                        "kind": row.kind,
                        "body": row.body,
                        "document": row.document_path,
                        "status": row.status,
                    }
                    for row in rows
                ]

    return app


def app_factory() -> FastAPI:
    """Entry point for ``uvicorn --factory app.main:app_factory``."""
    return create_app()
