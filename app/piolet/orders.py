"""Quotes and reservations: the state changes behind the conversation.

Invariants:

* A customer has at most one ACTIVE quote. A new quote supersedes the old one.
* Quote numbers count up per customer (1, 2, 3 ...), unique per customer.
* Confirming reserves stock atomically: every line is decremented with a
  conditional UPDATE (``stock >= quantity``), all or nothing.
* A quote is reserved at most once (unique ``reservation.quote_id``).
* A quote can be confirmed only while it is valid (``valid_for`` from its
  creation): prices and stock it was based on may have changed since.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.db import as_utc, utcnow
from app.piolet.models import Product, Quote, QuoteLine, QuoteStatus, Reservation
from app.piolet.pricing import InvalidLineRequest, LineRequest, PricedLine, money, price_line


class UnknownProduct(InvalidLineRequest):
    pass


@dataclass(frozen=True)
class StockShortage:
    product_ref: str
    product_name: str
    requested: int
    available: int


class InsufficientStock(Exception):
    def __init__(self, shortages: list[StockShortage]) -> None:
        super().__init__("insufficient stock")
        self.shortages = shortages


def price_request(session: Session, requests: list[LineRequest]) -> list[PricedLine]:
    """Price every line against the current catalogue. Raises
    ``UnknownProduct`` or ``InsufficientStock``; does not write anything."""
    if not requests:
        raise InvalidLineRequest("the quote has no products")
    refs = {r.product_ref for r in requests}
    products = {p.ref: p for p in session.scalars(select(Product).where(Product.ref.in_(refs)))}
    missing = sorted(refs - products.keys())
    if missing:
        raise UnknownProduct(f"unknown product reference(s): {', '.join(missing)}")

    lines = [
        price_line(
            request,
            product_name=products[request.product_ref].name,
            area_per_board_m2=products[request.product_ref].area_per_board_m2,
            unit_price_eur=products[request.product_ref].unit_price_eur,
        )
        for request in requests
    ]
    _check_stock(lines, products)
    return lines


def _check_stock(lines: list[PricedLine], products: dict[str, Product]) -> None:
    needed: dict[str, int] = {}
    for line in lines:
        needed[line.product_ref] = needed.get(line.product_ref, 0) + line.quantity
    shortages = [
        StockShortage(ref, products[ref].name, qty, products[ref].stock)
        for ref, qty in needed.items()
        if qty > products[ref].stock
    ]
    if shortages:
        raise InsufficientStock(shortages)


def active_quote(session: Session, customer_phone: str) -> Quote | None:
    return session.scalars(
        select(Quote)
        .where(Quote.customer_phone == customer_phone, Quote.status == QuoteStatus.ACTIVE)
        .order_by(Quote.number.desc())
    ).first()


def get_quote(session: Session, customer_phone: str, number: int) -> Quote | None:
    return session.scalars(
        select(Quote).where(Quote.customer_phone == customer_phone, Quote.number == number)
    ).first()


@dataclass(frozen=True)
class QuoteCreated:
    quote: Quote
    replaced_number: int | None


def create_quote(
    session: Session, customer_phone: str, requests: list[LineRequest]
) -> QuoteCreated:
    lines = price_request(session, requests)

    previous = active_quote(session, customer_phone)
    if previous is not None:
        previous.status = QuoteStatus.SUPERSEDED
        previous.closed_at = utcnow()

    last_number = session.scalar(
        select(func.max(Quote.number)).where(Quote.customer_phone == customer_phone)
    )
    quote = Quote(
        customer_phone=customer_phone,
        number=(last_number or 0) + 1,
        status=QuoteStatus.ACTIVE,
        total_eur=money(sum((line.line_total_eur for line in lines), Decimal(0))),
        replaces_quote_id=previous.id if previous else None,
        lines=[
            QuoteLine(
                product_ref=line.product_ref,
                requested_area_m2=line.requested_area_m2,
                quantity=line.quantity,
                unit_price_eur=line.unit_price_eur,
                line_total_eur=line.line_total_eur,
            )
            for line in lines
        ],
    )
    session.add(quote)
    session.flush()
    return QuoteCreated(quote=quote, replaced_number=previous.number if previous else None)


# --- confirmation ------------------------------------------------------------------


@dataclass(frozen=True)
class Confirmed:
    quote: Quote
    reservation: Reservation


@dataclass(frozen=True)
class AlreadyConfirmed:
    quote: Quote
    reservation: Reservation


@dataclass(frozen=True)
class NoActiveQuote:
    pass


@dataclass(frozen=True)
class QuoteNotFound:
    number: int
    active_number: int | None


@dataclass(frozen=True)
class QuoteNotActive:
    quote: Quote
    active_number: int | None


@dataclass(frozen=True)
class QuoteExpired:
    quote: Quote
    valid_for: timedelta


@dataclass(frozen=True)
class OutOfStockAtConfirmation:
    quote: Quote
    shortages: list[StockShortage]


ConfirmOutcome = (
    Confirmed
    | AlreadyConfirmed
    | NoActiveQuote
    | QuoteNotFound
    | QuoteNotActive
    | QuoteExpired
    | OutOfStockAtConfirmation
)


def confirm_quote(
    session: Session,
    customer_phone: str,
    number: int | None,
    valid_for: timedelta | None = None,
) -> ConfirmOutcome:
    """Confirm quote ``number`` (or the active quote when ``number`` is None).
    ``valid_for`` None means quotes do not expire."""
    current = active_quote(session, customer_phone)
    active_number = current.number if current else None

    if number is None:
        if current is None:
            return NoActiveQuote()
        quote = current
    else:
        found = get_quote(session, customer_phone, number)
        if found is None:
            return QuoteNotFound(number, active_number)
        quote = found

    if quote.status == QuoteStatus.CONFIRMED:
        existing = session.scalars(
            select(Reservation).where(Reservation.quote_id == quote.id)
        ).one()
        return AlreadyConfirmed(quote, existing)
    if quote.status != QuoteStatus.ACTIVE:
        return QuoteNotActive(quote, active_number)
    if valid_for is not None and as_utc(quote.created_at) + valid_for < utcnow():
        quote.status = QuoteStatus.EXPIRED
        quote.closed_at = utcnow()
        return QuoteExpired(quote, valid_for)

    # Stock moves only inside this savepoint: if any line is short, every
    # decrement made for the earlier lines is rolled back with it.
    shortages: list[StockShortage] = []
    savepoint = session.begin_nested()
    for line in quote.lines:
        result = session.execute(
            update(Product)
            .where(Product.ref == line.product_ref, Product.stock >= line.quantity)
            .values(stock=Product.stock - line.quantity)
        )
        if result.rowcount == 0:  # type: ignore[attr-defined]
            product = session.get(Product, line.product_ref)
            shortages.append(
                StockShortage(
                    line.product_ref,
                    product.name if product else line.product_ref,
                    line.quantity,
                    product.stock if product else 0,
                )
            )
    if shortages:
        savepoint.rollback()
        return OutOfStockAtConfirmation(quote, shortages)
    savepoint.commit()

    reservation = Reservation(
        reference=f"PIO-{secrets.token_hex(3).upper()}",
        quote_id=quote.id,
        customer_phone=customer_phone,
        total_eur=quote.total_eur,
    )
    quote.status = QuoteStatus.CONFIRMED
    quote.closed_at = utcnow()
    session.add(reservation)
    session.flush()
    return Confirmed(quote, reservation)


def cancel_active_quote(session: Session, customer_phone: str) -> Quote | None:
    quote = active_quote(session, customer_phone)
    if quote is not None:
        quote.status = QuoteStatus.CANCELLED
        quote.closed_at = utcnow()
    return quote
