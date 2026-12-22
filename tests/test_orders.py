from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import Database
from app.piolet import orders
from app.piolet.catalogue import search_catalogue, seed_catalogue, top_matches
from app.piolet.models import Product, QuoteStatus
from app.piolet.pricing import LineRequest

PHONE = "33600000001"


@pytest.fixture
def session(db: Database, settings: Settings):
    with db.session() as s:
        seed_catalogue(s, settings.piolet_catalogue_file)
        yield s


def test_catalogue_search_resolves_and_flags_ambiguity(session: Session) -> None:
    assert [h.product.ref for h in top_matches(search_catalogue(session, "standard boards"))] == [
        "STD"
    ]
    assert [
        h.product.ref
        for h in top_matches(search_catalogue(session, "large-format moisture-resistant boards"))
    ] == ["HYD"]
    ambiguous = top_matches(search_catalogue(session, "moisture-resistant boards"))
    assert sorted(h.product.ref for h in ambiguous) == ["HYD", "MINI"]


@pytest.mark.parametrize(
    ("query", "refs"),
    [
        # "large" is a weak word: it does not compete with "standard".
        ("a large quantity of standard boards", ["STD"]),
        # ... but it still picks between two otherwise equal products.
        ("large moisture resistant boards", ["HYD"]),
        ("Large-Format moisture resistant", ["HYD"]),  # hyphens and case do not matter
        ("5 plaques hydrofuges grand format", ["HYD"]),
        ("the compact ones", ["MINI"]),
    ],
)
def test_catalogue_search_weak_words(session: Session, query: str, refs: list[str]) -> None:
    assert [h.product.ref for h in top_matches(search_catalogue(session, query))] == refs


def test_catalogue_reload_updates_prices_not_stock(
    session: Session, settings: Settings, tmp_path
) -> None:
    session.get(Product, "HYD").stock = 7  # reservations consumed some
    changed = settings.piolet_catalogue_file.read_text(encoding="utf-8").replace(
        '"14.80"', '"15.10"'
    )
    path = tmp_path / "catalogue.yaml"
    path.write_text(changed, encoding="utf-8")

    assert seed_catalogue(session, path) == 0
    hyd = session.get(Product, "HYD")
    assert (hyd.unit_price_eur, hyd.stock) == (Decimal("15.10"), 7)


def test_new_quote_supersedes_the_open_one(session: Session) -> None:
    first = orders.create_quote(session, PHONE, [LineRequest("STD", area_m2=Decimal(7))])
    second = orders.create_quote(session, PHONE, [LineRequest("HYD", pieces=5)])

    assert (first.quote.number, first.quote.total_eur) == (1, Decimal("27.60"))
    assert (second.quote.number, second.replaced_number) == (2, 1)
    assert second.quote.total_eur == Decimal("74.00")
    assert first.quote.status == QuoteStatus.SUPERSEDED
    assert orders.active_quote(session, PHONE) is second.quote


def test_confirm_reserves_stock_once(session: Session) -> None:
    orders.create_quote(session, PHONE, [LineRequest("STD", area_m2=Decimal(7))])
    orders.create_quote(session, PHONE, [LineRequest("HYD", pieces=5)])

    assert isinstance(orders.confirm_quote(session, PHONE, 1), orders.QuoteNotActive)

    outcome = orders.confirm_quote(session, PHONE, 2)
    assert isinstance(outcome, orders.Confirmed)
    assert session.get(Product, "HYD").stock == 7  # type: ignore[union-attr]

    again = orders.confirm_quote(session, PHONE, 2)
    assert isinstance(again, orders.AlreadyConfirmed)
    assert again.reservation.id == outcome.reservation.id
    assert session.get(Product, "HYD").stock == 7  # type: ignore[union-attr]


def test_quote_refused_when_stock_is_short(session: Session) -> None:
    with pytest.raises(orders.InsufficientStock) as exc:
        orders.create_quote(session, PHONE, [LineRequest("HYD", pieces=13)])
    assert exc.value.shortages[0].available == 12


def test_confirmation_is_all_or_nothing(session: Session) -> None:
    orders.create_quote(
        session, PHONE, [LineRequest("STD", pieces=2), LineRequest("HYD", pieces=10)]
    )
    session.get(Product, "HYD").stock = 3  # type: ignore[union-attr]  # sold elsewhere meanwhile
    session.flush()

    outcome = orders.confirm_quote(session, PHONE, None)

    assert isinstance(outcome, orders.OutOfStockAtConfirmation)
    session.expire_all()
    assert session.get(Product, "STD").stock == 40  # type: ignore[union-attr]  # rolled back
    assert orders.active_quote(session, PHONE) is not None


def test_cancel_closes_the_open_quote(session: Session) -> None:
    orders.create_quote(session, PHONE, [LineRequest("MINI", pieces=4)])
    cancelled = orders.cancel_active_quote(session, PHONE)
    assert cancelled is not None and cancelled.status == QuoteStatus.CANCELLED
    assert isinstance(orders.confirm_quote(session, PHONE, None), orders.NoActiveQuote)
