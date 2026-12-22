"""Conversation-level rules found missing in review: answering the ambiguity
question, confirming with a plain "yes", the model claiming an order changed,
and quotes that expired. Through the real webhook; only the LLM is scripted."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, select

from app.db import utcnow
from app.piolet.models import Product, Quote, QuoteStatus, Reservation
from tests.conftest import ScriptedChatModel, post_signed, say, text_payload, tool

AREA_REQUEST = "I need 7 square metres of moisture-resistant boards"
PIECES_REQUEST = "Five standard boards please"
WHICH_ONE = "Large-format (HYD) or compact (MINI)?"


def replies(whatsapp) -> list[str]:
    return [body for _, body in whatsapp.sent]


def reservations(db) -> int:
    with db.session() as s:
        return s.scalar(select(func.count()).select_from(Reservation)) or 0


def test_answering_which_board_keeps_the_area(make_client, whatsapp) -> None:
    client, _ = make_client(
        ScriptedChatModel(
            {
                AREA_REQUEST: [
                    tool("search_catalogue", query="moisture-resistant boards"),
                    tool("ask_customer", question=WHICH_ONE),
                ],
                "the compact one": [
                    tool("search_catalogue", query="compact moisture-resistant board"),
                    tool("create_quote", items=[{"product_ref": "MINI", "area_m2": 7}]),
                ],
            }
        )
    )
    post_signed(client, text_payload(AREA_REQUEST, "w1"))
    post_signed(client, text_payload("the compact one", "w2"))

    quote = replies(whatsapp)[-1]
    # 7 m² / 1.5 m² = 4.67 -> 5 boards; "one" is not a board count here.
    assert "5 pieces at €8.90 each (7 m² at 1.5 m² per board" in quote
    assert "Total to pay: €44.50." in quote


def quoted_then(reply: str, model_turns=None) -> ScriptedChatModel:
    script = {
        PIECES_REQUEST: [
            tool("search_catalogue", query="standard boards"),
            tool("create_quote", items=[{"product_ref": "STD", "pieces": 5}]),
        ]
    }
    if model_turns is not None:
        script[reply] = model_turns
    return ScriptedChatModel(script)


def test_yes_after_a_quote_confirms_it(make_client, whatsapp, db) -> None:
    client, _ = make_client(quoted_then("Yes"))
    post_signed(client, text_payload(PIECES_REQUEST, "w1"))
    post_signed(client, text_payload("Yes", "w2"))

    assert replies(whatsapp)[-1].startswith("Your order is confirmed!")
    assert reservations(db) == 1


def test_thanks_after_a_quote_is_not_an_order(make_client, whatsapp, db) -> None:
    client, _ = make_client(quoted_then("thanks", [say("You're welcome!")]))
    post_signed(client, text_payload(PIECES_REQUEST, "w1"))
    post_signed(client, text_payload("thanks", "w2"))

    assert replies(whatsapp)[-1] == "You're welcome!"
    assert reservations(db) == 0
    with db.session() as s:
        assert s.scalars(select(Quote)).one().status == QuoteStatus.ACTIVE


def test_yes_to_a_question_is_not_a_confirmation(make_client, whatsapp, db) -> None:
    client, _ = make_client(
        ScriptedChatModel(
            {
                PIECES_REQUEST: [
                    tool("search_catalogue", query="standard boards"),
                    tool("create_quote", items=[{"product_ref": "STD", "pieces": 5}]),
                ],
                "and some moisture-resistant ones": [tool("ask_customer", question=WHICH_ONE)],
                "yes": [tool("ask_customer", question=WHICH_ONE)],
            }
        )
    )
    post_signed(client, text_payload(PIECES_REQUEST, "w1"))
    post_signed(client, text_payload("and some moisture-resistant ones", "w2"))
    post_signed(client, text_payload("yes", "w3"))  # an answer to "which one?"

    assert replies(whatsapp)[-1] == WHICH_ONE
    assert reservations(db) == 0


def test_model_cannot_claim_an_order_is_confirmed(make_client, whatsapp, db) -> None:
    client, _ = make_client(
        quoted_then("Go on then, book it", [say("Great, your order is confirmed! Thanks.")])
    )
    post_signed(client, text_payload(PIECES_REQUEST, "w1"))
    post_signed(client, text_payload("Go on then, book it", "w2"))

    reply = replies(whatsapp)[-1]
    assert "confirmed!" not in reply
    assert reply.startswith("Your quote 1 is not confirmed yet.")
    assert "I confirm quote 1." in reply
    assert reservations(db) == 0


def test_cancel_with_a_reason_still_cancels(make_client, whatsapp, db) -> None:
    client, _ = make_client(quoted_then("No, cancel it, I don't need it anymore"))
    post_signed(client, text_payload(PIECES_REQUEST, "w1"))
    post_signed(client, text_payload("No, cancel it, I don't need it anymore", "w2"))

    assert replies(whatsapp)[-1] == "Quote 1 is cancelled. Nothing was reserved."


def test_expired_quote_cannot_be_confirmed(make_client, whatsapp, db) -> None:
    client, _ = make_client(quoted_then("I confirm quote 1."))
    post_signed(client, text_payload(PIECES_REQUEST, "w1"))
    with db.session() as s:
        quote = s.scalars(select(Quote)).one()
        quote.created_at = utcnow() - timedelta(hours=73)

    post_signed(client, text_payload("I confirm quote 1.", "w2"))

    assert replies(whatsapp)[-1].startswith("Quote 1 has expired (quotes are valid for 72 hours)")
    with db.session() as s:
        assert s.scalars(select(Quote)).one().status == QuoteStatus.EXPIRED
        assert s.get(Product, "STD").stock == 40
    assert reservations(db) == 0
