"""Customer-facing wording. Every price shown to a customer is built here from
stored quote lines, never from LLM output."""

from __future__ import annotations

from app.piolet import orders
from app.piolet.models import Product, Quote
from app.piolet.pricing import format_area, format_eur


def quote_message(quote: Quote, replaced_number: int | None, products: dict[str, Product]) -> str:
    header = f"Quote {quote.number}"
    if replaced_number is not None:
        header += f" • Replaces quote {replaced_number}."
    lines = [header]
    for line in quote.lines:
        product = products[line.product_ref]
        unit = "piece" if line.quantity == 1 else "pieces"
        text = (
            f"{product.name} ({product.ref}), {line.quantity} {unit} at "
            f"{format_eur(line.unit_price_eur)} each"
        )
        if line.requested_area_m2 is not None:
            text += (
                f" ({format_area(line.requested_area_m2)} m² at "
                f"{format_area(product.area_per_board_m2)} m² per board, rounded up "
                "to whole boards)"
            )
        lines.append(f"{text}.")
    lines.append(f"Total to pay: {format_eur(quote.total_eur)}.")
    lines.append(
        f"To order, write or say “I confirm quote {quote.number}.” "
        "You can also change the request or reply “Cancel.”"
    )
    return "\n".join(lines)


def confirmed_message(outcome: orders.Confirmed) -> str:
    items = ", ".join(f"{line.quantity} x {line.product_ref}" for line in outcome.quote.lines)
    return (
        "Your order is confirmed!\n"
        f"Reservation {outcome.reservation.reference} (quote {outcome.quote.number}): {items}. "
        f"Total to pay: {format_eur(outcome.reservation.total_eur)}."
    )


def already_confirmed_message(outcome: orders.AlreadyConfirmed) -> str:
    return (
        f"Quote {outcome.quote.number} is already confirmed "
        f"(reservation {outcome.reservation.reference}). Nothing more to do."
    )


def confirm_problem_message(outcome: orders.ConfirmOutcome) -> str:
    match outcome:
        case orders.NoActiveQuote():
            return "You have no open quote to confirm. Tell me what you need and I'll quote it."
        case orders.QuoteNotFound(number=number, active_number=active):
            suffix = f" Your open quote is quote {active}." if active else ""
            return f"I can't find quote {number}.{suffix}"
        case orders.QuoteNotActive(quote=quote, active_number=active):
            reason = {
                "superseded": "was replaced",
                "cancelled": "was cancelled",
            }.get(quote.status, "is closed")
            suffix = (
                f" To order, write “I confirm quote {active}.”"
                if active
                else " Tell me what you need and I'll make a new quote."
            )
            return f"Quote {quote.number} {reason}, so it can't be confirmed.{suffix}"
        case orders.QuoteExpired(quote=quote, valid_for=valid_for):
            hours = int(valid_for.total_seconds() // 3600)
            return (
                f"Quote {quote.number} has expired (quotes are valid for {hours} hours), "
                "so it can't be confirmed. Tell me what you need and I'll make a new quote "
                "with today's prices and stock."
            )
        case orders.OutOfStockAtConfirmation(shortages=shortages):
            parts = "; ".join(
                f"{s.product_name} ({s.product_ref}): {s.available} left, {s.requested} needed"
                for s in shortages
            )
            return (
                f"Sorry, stock changed since the quote: {parts}. "
                "Nothing was reserved. Tell me how you'd like to adjust the order."
            )
    return "Sorry, I couldn't confirm that quote."


def cancelled_message(quote: Quote | None) -> str:
    if quote is None:
        return "There's no open quote to cancel. Tell me what you need when you're ready."
    return f"Quote {quote.number} is cancelled. Nothing was reserved."


def stock_problem_message(exc: orders.InsufficientStock) -> str:
    parts = "; ".join(
        f"{s.product_name} ({s.product_ref}): only {s.available} in stock, {s.requested} needed"
        for s in exc.shortages
    )
    return (
        f"Sorry, not enough stock. {parts}. Would you like a smaller quantity or another product?"
    )


def how_to_order_message(open_quote_number: int | None) -> str:
    """Sent instead of a model answer that claimed an order was confirmed or
    cancelled: only the customer's own command does that."""
    if open_quote_number is None:
        return (
            "You have no open quote. Tell me the product and quantity you need and I'll quote it."
        )
    return (
        f"Your quote {open_quote_number} is not confirmed yet. To order, write or say "
        f"“I confirm quote {open_quote_number}.” You can also change the request or reply "
        "“Cancel.”"
    )


GAVE_UP_MESSAGE = (
    "Sorry, I didn't catch that. Tell me the product and the quantity, for example "
    "“10 m² of standard boards” or “5 compact moisture-resistant boards”."
)
VOICE_FAILED_MESSAGE = "Sorry, I couldn't understand the voice note. Could you type your request?"
UNSUPPORTED_MESSAGE = (
    "I can read text messages and voice notes. Tell me the product and quantity you need."
)
ERROR_MESSAGE = "Sorry, something went wrong on our side. Please send your message again."


def heard_prefix(transcript: str) -> str:
    return f"🎤 I heard: “{transcript}”\n\n"
