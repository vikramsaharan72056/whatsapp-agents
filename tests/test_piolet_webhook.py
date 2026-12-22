"""The brief's scenario end to end, through the real webhook, inbox, agent
loop, database and reply wording. Only the LLM is scripted."""

from sqlalchemy import func, select

from app.inbox.models import InboundMessage, OutboundMessage
from app.piolet.models import Product, Quote, Reservation
from tests.conftest import CUSTOMER, ScriptedChatModel, post_signed, say, text_payload, tool

MSG_1 = "I need seven square metres of standard boards."
MSG_2 = "No, actually, five large-format moisture-resistant boards."
MSG_3 = "I confirm quote 2."

SCENARIO = ScriptedChatModel(
    {
        MSG_1: [
            tool("search_catalogue", query="standard boards"),
            tool("create_quote", items=[{"product_ref": "STD", "area_m2": 7}]),
        ],
        MSG_2: [
            tool("search_catalogue", query="large-format moisture-resistant boards"),
            tool("create_quote", items=[{"product_ref": "HYD", "pieces": 5}]),
        ],
    }
)


def test_brief_scenario(make_client, whatsapp, db) -> None:
    client, _ = make_client(SCENARIO)

    assert post_signed(client, text_payload(MSG_1, "wamid.1")).status_code == 200
    quote_1 = whatsapp.sent[-1][1]
    assert quote_1.startswith("Quote 1\n")
    assert "3 pieces at €9.20 each" in quote_1
    assert "Total to pay: €27.60." in quote_1

    post_signed(client, text_payload(MSG_2, "wamid.2"))
    quote_2 = whatsapp.sent[-1][1]
    assert quote_2 == (
        "Quote 2 • Replaces quote 1.\n"
        "Large-format moisture-resistant board (HYD), 5 pieces at €14.80 each.\n"
        "Total to pay: €74.00.\n"
        "To order, write or say “I confirm quote 2.” You can also change the request or "
        "reply “Cancel.”"
    )

    post_signed(client, text_payload(MSG_3, "wamid.3"))
    confirmation = whatsapp.sent[-1][1]
    assert confirmation.startswith("Your order is confirmed!")
    assert "Total to pay: €74.00." in confirmation

    with db.session() as s:
        assert s.get(Product, "HYD").stock == 7
        assert s.scalar(select(func.count()).select_from(Reservation)) == 1
    assert all(to == CUSTOMER for to, _ in whatsapp.sent)


def test_redelivered_webhook_is_processed_once(make_client, whatsapp, db) -> None:
    client, _ = make_client(SCENARIO)
    payload = text_payload(MSG_1, "wamid.dup")

    for _ in range(3):
        assert post_signed(client, payload).status_code == 200

    assert len(whatsapp.sent) == 1
    with db.session() as s:
        assert s.scalar(select(func.count()).select_from(InboundMessage)) == 1
        assert s.scalar(select(func.count()).select_from(OutboundMessage)) == 1


def test_bad_signature_is_rejected(make_client, whatsapp) -> None:
    client, _ = make_client(SCENARIO)
    response = post_signed(client, text_payload(MSG_1, "wamid.x"), secret="wrong-secret")
    assert response.status_code == 401
    assert whatsapp.sent == []


def test_subscription_check(make_client) -> None:
    client, _ = make_client(SCENARIO)
    ok = client.get(
        "/webhook",
        params={"hub.mode": "subscribe", "hub.verify_token": "verify-me", "hub.challenge": "42"},
    )
    assert (ok.status_code, ok.text) == (200, "42")
    bad = client.get(
        "/webhook",
        params={"hub.mode": "subscribe", "hub.verify_token": "nope", "hub.challenge": "42"},
    )
    assert bad.status_code == 403


def test_ambiguous_request_gets_a_question(make_client, whatsapp) -> None:
    message = "Five moisture-resistant boards please"
    question = "Do you want the large-format (HYD) or the compact (MINI) moisture-resistant board?"
    client, _ = make_client(
        ScriptedChatModel(
            {
                message: [
                    tool("search_catalogue", query="moisture-resistant boards"),
                    tool("ask_customer", question=question),
                ]
            }
        )
    )

    post_signed(client, text_payload(message, "wamid.amb"))

    assert whatsapp.sent[-1][1] == question


def test_price_in_prose_is_never_sent(make_client, whatsapp) -> None:
    message = "How much for 2 standard boards?"
    client, _ = make_client(
        ScriptedChatModel(
            {
                message: [
                    say("That is €5 in total."),  # made-up price: must not reach the customer
                    tool("create_quote", items=[{"product_ref": "STD", "pieces": 2}]),
                ]
            }
        )
    )

    post_signed(client, text_payload(message, "wamid.prose"))

    reply = whatsapp.sent[-1][1]
    assert "€5 in total" not in reply
    assert "Total to pay: €18.40." in reply


def test_stock_shortage_reply_comes_from_code(make_client, whatsapp, db) -> None:
    message = "13 large-format moisture-resistant boards"  # only 12 in stock
    client, _ = make_client(
        ScriptedChatModel(
            {message: [tool("create_quote", items=[{"product_ref": "HYD", "pieces": 13}])]}
        )
    )

    post_signed(client, text_payload(message, "wamid.stock"))

    reply = whatsapp.sent[-1][1]
    assert "only 12 in stock, 13 needed" in reply
    with db.session() as s:
        assert s.scalar(select(func.count()).select_from(Quote)) == 0


def test_board_count_is_not_turned_into_an_area(make_client, whatsapp) -> None:
    # Seen with qwen2.5:7b: "five boards" sent as area_m2=15. The guard sends
    # it back and the model retries with pieces.
    client, _ = make_client(
        ScriptedChatModel(
            {
                MSG_2: [
                    tool("create_quote", items=[{"product_ref": "HYD", "area_m2": 15}]),
                    tool("create_quote", items=[{"product_ref": "HYD", "pieces": 5}]),
                ]
            }
        )
    )

    post_signed(client, text_payload(MSG_2, "wamid.guard"))

    reply = whatsapp.sent[-1][1]
    assert "5 pieces at €14.80 each." in reply
    assert "m²" not in reply


def test_imitated_quote_in_prose_is_never_sent(make_client, whatsapp, db) -> None:
    # Seen with qwen2.5:7b after a voice note: a quote written as plain text,
    # with no create_quote call and no real total.
    fake = "Quote 2\nHYD, 5 pieces.\nTotal to pay: Calculated for you."
    client, _ = make_client(ScriptedChatModel({MSG_2: [say(fake), say(fake)]}))

    post_signed(client, text_payload(MSG_2, "wamid.fake"))

    assert "Calculated for you" not in whatsapp.sent[-1][1]
    with db.session() as s:
        assert s.scalar(select(func.count()).select_from(Quote)) == 0
