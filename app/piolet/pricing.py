"""Quantity and price calculation. Pure functions, no I/O.

Rule from the brief: quantities round up to whole boards, so 7 m² of 3 m²
boards is 3 boards.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")
MAX_AREA_M2 = Decimal("10000")
MAX_PIECES = 10_000


class InvalidLineRequest(ValueError):
    """A request the customer has to restate; the message says what is wrong."""


@dataclass(frozen=True)
class LineRequest:
    product_ref: str
    area_m2: Decimal | None = None
    pieces: int | None = None

    def __post_init__(self) -> None:
        if (self.area_m2 is None) == (self.pieces is None):
            raise InvalidLineRequest("give either an area in m² or a number of pieces, not both")
        if self.area_m2 is not None and not (Decimal(0) < self.area_m2 <= MAX_AREA_M2):
            raise InvalidLineRequest(f"area must be between 0 and {MAX_AREA_M2} m²")
        if self.pieces is not None and not (0 < self.pieces <= MAX_PIECES):
            raise InvalidLineRequest(f"pieces must be between 1 and {MAX_PIECES}")


@dataclass(frozen=True)
class PricedLine:
    product_ref: str
    product_name: str
    requested_area_m2: Decimal | None
    area_per_board_m2: Decimal
    quantity: int
    unit_price_eur: Decimal
    line_total_eur: Decimal


def boards_for_area(area_m2: Decimal, area_per_board_m2: Decimal) -> int:
    """Whole boards needed to cover ``area_m2``, rounded up."""
    if area_per_board_m2 <= 0:
        raise ValueError("area per board must be positive")
    return int((area_m2 / area_per_board_m2).to_integral_value(rounding=ROUND_CEILING))


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def price_line(
    request: LineRequest,
    *,
    product_name: str,
    area_per_board_m2: Decimal,
    unit_price_eur: Decimal,
) -> PricedLine:
    quantity = (
        boards_for_area(request.area_m2, area_per_board_m2)
        if request.area_m2 is not None
        else int(request.pieces or 0)
    )
    return PricedLine(
        product_ref=request.product_ref,
        product_name=product_name,
        requested_area_m2=request.area_m2,
        area_per_board_m2=area_per_board_m2,
        quantity=quantity,
        unit_price_eur=money(unit_price_eur),
        line_total_eur=money(unit_price_eur * quantity),
    )


def format_eur(value: Decimal) -> str:
    return f"€{money(value):.2f}"


def format_area(value: Decimal) -> str:
    """3 -> "3", 1.50 -> "1.5"."""
    normalized = value.normalize()
    return f"{normalized:f}"
