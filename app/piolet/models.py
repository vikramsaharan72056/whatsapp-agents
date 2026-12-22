"""PIOLET catalogue, quotes and reservations.

Money is stored as ``Numeric`` and handled as ``Decimal``; floats never touch
a price.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, utcnow


class QuoteStatus(StrEnum):
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    CANCELLED = "cancelled"
    CONFIRMED = "confirmed"
    EXPIRED = "expired"


class Product(Base):
    __tablename__ = "piolet_product"
    __table_args__ = (CheckConstraint("stock >= 0", name="ck_product_stock_non_negative"),)

    ref: Mapped[str] = mapped_column(String(16), primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    area_per_board_m2: Mapped[Decimal] = mapped_column(Numeric(8, 2))
    unit_price_eur: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    stock: Mapped[int] = mapped_column(Integer)
    keywords: Mapped[str] = mapped_column(String(512), default="")
    # Generic words ("large", "small") that describe the product but also
    # appear in unrelated phrases ("a large quantity of standard boards").
    weak_keywords: Mapped[str] = mapped_column(String(512), default="", server_default="")


class Quote(Base):
    __tablename__ = "piolet_quote"
    __table_args__ = (
        UniqueConstraint("customer_phone", "number", name="uq_quote_customer_number"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    customer_phone: Mapped[str] = mapped_column(String(32), index=True)
    number: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default=QuoteStatus.ACTIVE, index=True)
    total_eur: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    replaces_quote_id: Mapped[int | None] = mapped_column(ForeignKey("piolet_quote.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    lines: Mapped[list[QuoteLine]] = relationship(
        back_populates="quote", cascade="all, delete-orphan", order_by="QuoteLine.id"
    )


class QuoteLine(Base):
    __tablename__ = "piolet_quote_line"
    __table_args__ = (CheckConstraint("quantity > 0", name="ck_quote_line_quantity_positive"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    quote_id: Mapped[int] = mapped_column(ForeignKey("piolet_quote.id"), index=True)
    product_ref: Mapped[str] = mapped_column(ForeignKey("piolet_product.ref"))
    requested_area_m2: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    quantity: Mapped[int] = mapped_column(Integer)
    unit_price_eur: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    line_total_eur: Mapped[Decimal] = mapped_column(Numeric(10, 2))

    quote: Mapped[Quote] = relationship(back_populates="lines")


class Reservation(Base):
    """Created when a customer confirms a quote. One per quote, enforced by
    the unique ``quote_id``, so a repeated confirmation cannot reserve twice."""

    __tablename__ = "piolet_reservation"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    reference: Mapped[str] = mapped_column(String(32), unique=True)
    quote_id: Mapped[int] = mapped_column(ForeignKey("piolet_quote.id"), unique=True)
    customer_phone: Mapped[str] = mapped_column(String(32), index=True)
    total_eur: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
