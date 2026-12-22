import pytest

from app.piolet.agent import conversation_quantity_hint, quantity_hint
from app.piolet.intents import CancelIntent, ConfirmIntent, detect_intent


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("I confirm quote 2.", ConfirmIntent(2)),
        ("I confirm quote two.", ConfirmIntent(2)),  # voice transcript
        ("confirm quote #3", ConfirmIntent(3)),
        ("Confirm 2", ConfirmIntent(2)),
        ("I confirm", ConfirmIntent(None)),
        ("Je confirme le devis n°2", ConfirmIntent(2)),
        ("je confirme le devis deux", ConfirmIntent(2)),
        ("Cancel", CancelIntent()),
        ("cancel.", CancelIntent()),
        ("Annuler", CancelIntent()),
    ],
)
def test_commands(text: str, expected: object) -> None:
    assert detect_intent(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "I need seven square metres of standard boards.",
        "No, actually, five large-format moisture-resistant boards.",
        "Don't confirm yet",
        "je ne confirme pas",
        # A request that mentions cancelling is still a request.
        "cancel the standard ones and give me ten compact moisture-resistant boards instead",
        "",
    ],
)
def test_everything_else_goes_to_the_agent(text: str) -> None:
    assert detect_intent(text) is None


@pytest.mark.parametrize(
    ("text", "hint"),
    [
        ("I need seven square metres of standard boards.", "area"),
        ("10 m2 of compact", "area"),
        ("12m² please", "area"),
        ("No, actually, five large-format moisture-resistant boards.", "pieces"),
        ("8 plaques hydrofuges", "pieces"),
        ("the compact ones", None),
    ],
)
def test_quantity_hint(text: str, hint: str | None) -> None:
    assert quantity_hint(text) == hint


@pytest.mark.parametrize(
    "text",
    [
        "Yes",
        "ok",
        "OK go ahead",
        "yes please",
        "Oui",
        "oui merci",
        "oui d'accord",
        "c'est bon",
        "👍",
    ],
)
def test_plain_agreement_confirms_only_when_a_quote_awaits(text: str) -> None:
    assert detect_intent(text, awaiting_confirmation=True) == ConfirmIntent(None)
    assert detect_intent(text) is None


@pytest.mark.parametrize(
    "text",
    [
        # Politeness and reactions to a quote are not an order.
        "thanks",
        "thank you",
        "merci",
        "please",
        "great",
        "good",
        "fine",
        "super",
        "parfait",
        "perfect",
        "k",
        "great thanks",
        "sounds good",
        "👌",
        # Agreement with a change is a new request.
        "yes but make it 6",
        "ok and 3 compact ones",
        "no",
        "👎",
    ],
)
def test_only_clear_agreement_alone_confirms(text: str) -> None:
    assert detect_intent(text, awaiting_confirmation=True) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("No, cancel it, I don't need it anymore", CancelIntent()),
        ("Do not cancel", None),
        ("je confirme pas", None),
        ("don't cancel, I confirm quote 2", ConfirmIntent(2)),
    ],
)
def test_negation_applies_to_the_command_it_governs(text: str, expected: object) -> None:
    assert detect_intent(text) == expected


@pytest.mark.parametrize(
    ("text", "hint"),
    [
        ("the compact one", None),
        ("plutôt une plaque compacte", None),
        ("one standard board", "pieces"),
        ("just one large-format moisture-resistant board", "pieces"),
    ],
)
def test_one_is_a_quantity_only_when_it_counts_boards(text: str, hint: str | None) -> None:
    assert quantity_hint(text) == hint


def test_a_reply_without_a_quantity_keeps_the_previous_kind() -> None:
    area = [{"role": "user", "content": "7 m2 of moisture-resistant boards"}]
    pieces = [{"role": "user", "content": "4 moisture-resistant boards"}]
    command = [{"role": "user", "content": "I confirm quote 2"}]
    assert conversation_quantity_hint("the compact one", area) == "area"
    assert conversation_quantity_hint("the large format ones", pieces) == "pieces"
    assert conversation_quantity_hint("moisture-resistant please", command) is None
    assert conversation_quantity_hint("10 boards", area) == "pieces"
