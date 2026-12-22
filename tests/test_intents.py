import pytest

from app.piolet.agent import quantity_hint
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
