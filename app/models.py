"""Imports every ORM model so ``Base.metadata`` knows all tables
(used by ``Database.create_all`` and Alembic autogenerate)."""

from app.doctor.models import LabResult, PrescriptionDelivery
from app.inbox.models import InboundMessage, OutboundMessage
from app.piolet.models import Product, Quote, QuoteLine, Reservation

__all__ = [
    "InboundMessage",
    "LabResult",
    "OutboundMessage",
    "PrescriptionDelivery",
    "Product",
    "Quote",
    "QuoteLine",
    "Reservation",
]
