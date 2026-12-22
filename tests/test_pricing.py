from decimal import Decimal

import pytest

from app.piolet.pricing import InvalidLineRequest, LineRequest, boards_for_area, price_line


@pytest.mark.parametrize(
    ("area", "per_board", "boards"),
    [("7", "3", 3), ("6", "3", 2), ("6.01", "3", 3), ("7", "1.5", 5), ("0.5", "3", 1)],
)
def test_boards_round_up_to_whole_boards(area: str, per_board: str, boards: int) -> None:
    assert boards_for_area(Decimal(area), Decimal(per_board)) == boards


def test_brief_examples() -> None:
    # 7 m² of standard boards -> 3 boards x €9.20 = €27.60
    std = price_line(
        LineRequest("STD", area_m2=Decimal(7)),
        product_name="Standard board",
        area_per_board_m2=Decimal(3),
        unit_price_eur=Decimal("9.20"),
    )
    assert (std.quantity, std.line_total_eur) == (3, Decimal("27.60"))
    # 5 large-format moisture-resistant boards -> 5 x €14.80 = €74.00
    hyd = price_line(
        LineRequest("HYD", pieces=5),
        product_name="HYD",
        area_per_board_m2=Decimal(3),
        unit_price_eur=Decimal("14.80"),
    )
    assert (hyd.quantity, hyd.line_total_eur) == (5, Decimal("74.00"))


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"area_m2": Decimal(3), "pieces": 1},
        {"area_m2": Decimal(0)},
        {"pieces": 0},
        {"pieces": 100_000},
    ],
)
def test_line_request_needs_exactly_one_positive_quantity(kwargs: dict[str, object]) -> None:
    with pytest.raises(InvalidLineRequest):
        LineRequest("STD", **kwargs)  # type: ignore[arg-type]
