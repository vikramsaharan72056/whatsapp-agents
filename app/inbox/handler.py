"""The interface every route (PIOLET, doctor) implements."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from sqlalchemy.orm import Session

from app.inbox.models import InboundMessage


@dataclass(frozen=True)
class Reply:
    """One message to send back to the sender of the inbound message.

    ``dedupe_key`` overrides the default key (inbound id + position). Use it
    when the same thing must never be sent twice whatever triggered it, such
    as a prescription for a patient.
    """

    body: str | None = None
    document: Path | None = None
    filename: str | None = None
    dedupe_key: str | None = None


class RouteHandler(Protocol):
    def prepare(self, inbound: InboundMessage) -> None:
        """Slow work with no database writes (download, transcription). Runs
        outside the database transaction."""

    def handle(self, session: Session, inbound: InboundMessage) -> list[Reply]:
        """Decide the replies. Runs inside one database transaction together
        with the creation of the outbound rows."""
