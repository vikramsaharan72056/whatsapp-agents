"""The PIOLET ordering agent: an LLM with tools, inside fixed guardrails.

The model decides *what* the customer wants. Code decides everything that has
a right answer: matching products, board counts, prices, stock. The model sees
those results only through tool outputs.

A turn ends when the model calls ``create_quote`` successfully, calls
``ask_customer``, or answers in plain text. Plain text never reaches the
customer if it reads like a quote or claims an order was confirmed or
cancelled: those come only from code. Tool errors are returned to the
model so it can correct itself; after ``max_rounds`` the turn ends with a
request to rephrase.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from sqlalchemy.orm import Session

from app.common.logging import log_event
from app.llm.client import ChatModel, ToolCall
from app.piolet import orders
from app.piolet.catalogue import search_catalogue, top_matches
from app.piolet.intents import detect_intent
from app.piolet.models import Product, Quote
from app.piolet.pricing import (
    InvalidLineRequest,
    LineRequest,
    boards_for_area,
    format_area,
    format_eur,
)

logger = logging.getLogger(__name__)

TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "search_catalogue",
            "description": "Search PIOLET's catalogue. Returns either one matching product "
            "(result=match), several equally good options (result=ambiguous: ask the "
            "customer which one), or no match.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Product words from the customer, e.g. "
                        "'large-format moisture-resistant board'",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calculate_quantity",
            "description": "Number of whole boards needed to cover an area (rounded up).",
            "parameters": {
                "type": "object",
                "properties": {
                    "product_ref": {"type": "string"},
                    "area_m2": {"type": "number"},
                },
                "required": ["product_ref", "area_m2"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_stock",
            "description": "Whether a number of boards of a product is in stock.",
            "parameters": {
                "type": "object",
                "properties": {
                    "product_ref": {"type": "string"},
                    "quantity": {"type": "integer"},
                },
                "required": ["product_ref", "quantity"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_quote",
            "description": "Create the quote the customer receives. It replaces any open "
            "quote. Give each item EITHER area_m2 (only when the customer said square "
            "metres) OR pieces (when they said a number of boards), never both, and never "
            "convert one into the other. Prices and board counts are calculated for you.",
            "parameters": {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "product_ref": {"type": "string"},
                                "area_m2": {"type": "number"},
                                "pieces": {"type": "integer"},
                            },
                            "required": ["product_ref"],
                        },
                    },
                },
                "required": ["items"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ask_customer",
            "description": "Ask the customer one short question when the request is "
            "ambiguous or incomplete (which product, how much).",
            "parameters": {
                "type": "object",
                "properties": {"question": {"type": "string"}},
                "required": ["question"],
            },
        },
    },
]

SYSTEM_PROMPT = """You are PIOLET's WhatsApp ordering assistant. PIOLET sells building boards \
to site managers.

How to handle a request:
1. Call search_catalogue with the product words the customer used.
2. If exactly one product fits, call create_quote. If several products fit equally (for \
example "moisture-resistant" matches a large-format and a compact board), call ask_customer \
and name the options. Never guess between them.
3. If the quantity is missing, call ask_customer.
4. A new request replaces the previous one ("No, actually ..."): quote only the new request.

Rules:
- Copy the customer's quantity exactly as given, never convert it:
  "seven square metres" -> area_m2=7; "five boards" -> pieces=5.
- Never state a price, total or board count yourself: create_quote calculates them.
- Confirming or cancelling an order is handled outside this conversation; do not do it.
- Questions to the customer are one or two short sentences, in the customer's language.
- For anything unrelated to ordering boards, answer briefly and say what you can help with.

Catalogue:
{catalogue}

{active_quote}"""


@dataclass(frozen=True)
class QuoteReady:
    created: orders.QuoteCreated


@dataclass(frozen=True)
class AskCustomer:
    question: str


@dataclass(frozen=True)
class PlainReply:
    text: str


@dataclass(frozen=True)
class AgentGaveUp:
    reason: str


@dataclass(frozen=True)
class NotEnoughStock:
    """The customer asked for more than is in stock. The reply is written by
    code from the shortage figures, not by the model."""

    shortage: orders.InsufficientStock


@dataclass(frozen=True)
class ClaimedOrderChange:
    """The model's plain answer said an order was confirmed, reserved or
    cancelled. Only fixed rules change an order, so the text is dropped and
    the customer is told, by code, how to confirm the open quote."""

    open_quote_number: int | None


AgentOutcome = (
    QuoteReady | AskCustomer | PlainReply | NotEnoughStock | ClaimedOrderChange | AgentGaveUp
)


class OrderAgent:
    def __init__(self, model: ChatModel, max_rounds: int) -> None:
        self._model = model
        self._max_rounds = max_rounds

    def run(
        self,
        session: Session,
        customer_phone: str,
        message: str,
        history: list[dict[str, str]],
        catalogue: list[Product],
        current_quote: Quote | None,
    ) -> AgentOutcome:
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": _system_prompt(catalogue, current_quote)},
            *history,
            {"role": "user", "content": message},
        ]
        nudged_about_prices = False
        hint = conversation_quantity_hint(message, history)

        for round_number in range(1, self._max_rounds + 1):
            started = time.monotonic()
            turn = self._model.chat(messages, TOOLS)
            log_event(
                logger,
                logging.INFO,
                "piolet.agent.round",
                round=round_number,
                count=len(turn.tool_calls),
                duration_ms=int((time.monotonic() - started) * 1000),
            )

            if not turn.tool_calls:
                text = (turn.content or "").strip()
                if not text:
                    return AgentGaveUp("empty_answer")
                # Guardrail: the model cannot confirm or cancel, so it must not
                # say it did ("Great, your order is confirmed!" with nothing
                # reserved). Replaced, not retried: there is no right version.
                if _CLAIMS_ORDER_CHANGE.search(text):
                    return ClaimedOrderChange(current_quote.number if current_quote else None)
                # Guardrail: quotes and prices only come from create_quote. A
                # plain answer that reads like one (seen: a model imitating an
                # earlier quote with "Total to pay: Calculated for you.") is
                # sent back once; a second time, the customer is asked to restate.
                if _LOOKS_LIKE_A_QUOTE.search(text):
                    if nudged_about_prices:
                        return AgentGaveUp("quote_in_prose")
                    nudged_about_prices = True
                    messages.append(turn.as_message())
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "(system) Do not write quotes, totals or prices yourself. Call "
                                "create_quote, or ask_customer if something is unclear."
                            ),
                        }
                    )
                    continue
                return PlainReply(text)

            messages.append(turn.as_message())
            for call in turn.tool_calls:
                outcome = self._terminal_tool(session, customer_phone, call, hint)
                if outcome is not None:
                    return outcome
                result = self._run_tool(session, call, hint, message)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "name": call.name,
                        "content": json.dumps(result),
                    }
                )

        return AgentGaveUp("max_rounds")

    # -- tools ----------------------------------------------------------------------

    def _terminal_tool(
        self, session: Session, customer_phone: str, call: ToolCall, hint: QuantityHint
    ) -> AgentOutcome | None:
        """Run a tool that can end the turn. Returns None when it did not (a
        create_quote with invalid input), after which ``_run_tool`` reports the
        error to the model."""
        log_event(logger, logging.INFO, "piolet.agent.tool", tool=call.name)
        if call.name == "ask_customer":
            question = str(call.arguments.get("question", "")).strip()
            return AskCustomer(question) if question else None
        if call.name == "create_quote":
            try:
                requests = _quote_items(call.arguments.get("items"), hint)
                # Savepoint: a failed attempt leaves no partial quote behind.
                with session.begin_nested():
                    created = orders.create_quote(session, customer_phone, requests)
            except orders.InsufficientStock as exc:
                return NotEnoughStock(exc)
            except InvalidLineRequest:
                return None
            return QuoteReady(created)
        return None

    def _run_tool(
        self, session: Session, call: ToolCall, hint: QuantityHint, message: str
    ) -> dict[str, Any]:
        args = call.arguments
        try:
            if call.name == "search_catalogue":
                return _search_result(session, str(args.get("query", "")), message)
            if call.name == "calculate_quantity":
                product = _require_product(session, args.get("product_ref"))
                area = _to_decimal(args.get("area_m2"), "area_m2")
                boards = boards_for_area(area, product.area_per_board_m2)
                return {"product_ref": product.ref, "area_m2": float(area), "boards": boards}
            if call.name == "check_stock":
                product = _require_product(session, args.get("product_ref"))
                quantity = int(args.get("quantity", 0))
                return {
                    "product_ref": product.ref,
                    "requested": quantity,
                    "available": product.stock,
                    "in_stock": quantity <= product.stock,
                }
            if call.name == "create_quote":
                # Only reached when the terminal attempt was invalid: re-parse
                # to put the validation message in front of the model.
                _quote_items(args.get("items"), hint)
                return {"error": "invalid items"}
            return {"error": f"unknown tool {call.name}"}
        except (InvalidLineRequest, ValueError, TypeError) as exc:
            return {"error": str(exc)}


def _system_prompt(catalogue: list[Product], current_quote: Quote | None) -> str:
    lines = [
        f"- {p.ref}: {p.name}, {format_area(p.area_per_board_m2)} m² per board, "
        f"{format_eur(p.unit_price_eur)} per board, {p.stock} in stock"
        for p in catalogue
    ]
    if current_quote is None:
        active = "The customer has no open quote."
    else:
        items = ", ".join(f"{line.quantity} x {line.product_ref}" for line in current_quote.lines)
        active = (
            f"The customer's open quote is quote {current_quote.number} ({items}). "
            "A new request replaces it."
        )
    return SYSTEM_PROMPT.format(catalogue="\n".join(lines), active_quote=active)


def _search_result(session: Session, query: str, customer_message: str) -> dict[str, Any]:
    """Catalogue search with the decision spelled out, so the model does not
    have to interpret scores.

    A tie on the model's query is first broken with the customer's own words:
    small models sometimes shorten "large-format moisture-resistant boards" to
    "moisture-resistant boards", which would turn a clear request into a
    needless question.
    """
    top = top_matches(search_catalogue(session, query))
    if len(top) > 1:
        tied = {hit.product.ref for hit in top}
        by_customer = top_matches(
            [hit for hit in search_catalogue(session, customer_message) if hit.product.ref in tied]
        )
        if by_customer:
            top = by_customer
    if not top:
        return {"result": "no match", "next": "ask_customer to describe the product"}
    if len(top) == 1:
        return {
            "result": "match",
            "product": _product_view(top[0].product),
            "next": "create_quote with this product_ref",
        }
    return {
        "result": "ambiguous",
        "options": [_product_view(hit.product) for hit in top],
        "next": "ask_customer which of these options they want",
    }


def _product_view(product: Product) -> dict[str, Any]:
    return {
        "product_ref": product.ref,
        "name": product.name,
        "area_per_board_m2": float(product.area_per_board_m2),
        "unit_price_eur": float(product.unit_price_eur),
        "stock": product.stock,
    }


def _require_product(session: Session, ref: Any) -> Product:
    product = session.get(Product, str(ref or "").upper())
    if product is None:
        raise InvalidLineRequest(f"unknown product reference {ref!r}; call search_catalogue")
    return product


def _to_decimal(value: Any, name: str) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise InvalidLineRequest(f"{name} must be a number") from exc


_LOOKS_LIKE_A_QUOTE = re.compile(
    r"(€|\beur\b|\beuros?\b|\btotal\b|\bprice\b|\bquote\b|\bdevis\b|\bprix\b|\bpieces?\b)",
    re.IGNORECASE,
)
_CLAIMS_ORDER_CHANGE = re.compile(
    r"\b(confirmed|reserved|booked|placed|cancell?ed|reservation|"
    r"confirm[ée]e?s?|r[ée]serv[ée]e?s?|annul[ée]e?s?|enregistr[ée]e?s?)\b",
    re.IGNORECASE,
)

QuantityHint = Literal["area", "pieces"] | None

_AREA_UNIT = re.compile(
    r"(m²|m2|\bsq\.?\s?m\b|\bsqm\b|square\s+met(er|re)s?|met(er|re)s?\s+squared|"
    r"m[eè]tres?\s+carr[ée]s?)",
    re.IGNORECASE,
)
# "one"/"un"/"une" are also pronouns and articles ("the compact one", "une
# plaque plus petite"), so on their own they are not a quantity.
_ANY_NUMBER = re.compile(
    r"\b(\d+([.,]\d+)?|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"twenty|thirty|forty|fifty|hundred|deux|trois|quatre|cinq|six|sept|huit|neuf|dix|"
    r"vingt|trente|cent)\b",
    re.IGNORECASE,
)
# ... unless they count boards: "one standard board", "a single board".
_ONE_BOARD = re.compile(
    r"\b(?:one|a single|just one|only one)\s+(?:[\w-]+\s+){0,4}?(?:boards?|sheets?|pieces?)\b",
    re.IGNORECASE,
)


def quantity_hint(message: str) -> QuantityHint:
    """What kind of quantity the customer's own words give.

    "area" when they mention square metres, "pieces" when they give a number
    without an area unit ("five boards"), None when there is no number (the
    quantity is in an earlier message, e.g. "the compact one").
    """
    if _AREA_UNIT.search(message):
        return "area"
    if _ANY_NUMBER.search(message) or _ONE_BOARD.search(message):
        return "pieces"
    return None


def conversation_quantity_hint(message: str, history: list[dict[str, str]]) -> QuantityHint:
    """The quantity kind for this turn. A reply without a quantity ("the
    compact one", answering "large-format or compact?") keeps the kind the
    customer used in their previous message, so "7 m²" stays an area."""
    hint = quantity_hint(message)
    if hint is not None:
        return hint
    previous = next((turn for turn in reversed(history) if turn["role"] == "user"), None)
    if previous is None or detect_intent(previous["content"]) is not None:
        return None  # nothing before, or it was "I confirm quote 2": not a quantity
    return quantity_hint(previous["content"])


def _quote_items(raw: Any, hint: QuantityHint) -> list[LineRequest]:
    """Parse create_quote items and check them against the customer's words.

    Guardrail: small models sometimes turn "five boards" into area_m2=15.
    When the message gives a number but no area unit, an area is refused and
    the model is told to pass the number of pieces instead.
    """
    requests = _parse_items(raw)
    if hint == "pieces" and any(r.area_m2 is not None for r in requests):
        raise InvalidLineRequest(
            "the customer gave a number of boards, not an area: pass that number as "
            "pieces and leave area_m2 out"
        )
    return requests


def _parse_items(raw: Any) -> list[LineRequest]:
    if not isinstance(raw, list) or not raw:
        raise InvalidLineRequest("items must be a non-empty list")
    requests = []
    for item in raw:
        if not isinstance(item, dict):
            raise InvalidLineRequest("each item must be an object")
        area = item.get("area_m2")
        pieces = item.get("pieces")
        # Models sometimes send both or zero-valued placeholders; zero means "not given".
        area_value = _to_decimal(area, "area_m2") if area not in (None, 0, "0", "") else None
        pieces_value = int(pieces) if pieces not in (None, 0, "0", "") else None
        requests.append(
            LineRequest(
                product_ref=str(item.get("product_ref", "")).upper(),
                area_m2=area_value,
                pieces=pieces_value,
            )
        )
    return requests
