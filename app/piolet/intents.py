"""Fixed rules for the two messages that change an order's state.

Confirming and cancelling are not left to the LLM: a misread here would place
or drop an order. The rules cover typed text and voice transcripts
("I confirm quote two."), in English and French. Anything else goes to the
agent.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

_NUMBER_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "un": 1,
    "une": 1,
    "deux": 2,
    "trois": 3,
    "quatre": 4,
    "cinq": 5,
    "sept": 7,
    "huit": 8,
    "neuf": 9,
    "dix": 10,
    "onze": 11,
    "douze": 12,
}
_NUMBER = r"(\d{1,4}|" + "|".join(sorted(_NUMBER_WORDS, key=len, reverse=True)) + r")"

_CONFIRM = re.compile(r"\b(confirm|confirmed|confirms|confirme|confirmer|valide|valider)\b")
_QUOTE_NUMBER = re.compile(
    r"\b(?:quote|quotation|devis)\s*(?:number|no|nr|n|numero|#)?\s*" + _NUMBER + r"\b"
)
_CONFIRM_NUMBER = re.compile(r"\b(?:confirm|confirme|valide)\s+" + _NUMBER + r"\b")
_CANCEL = re.compile(r"\b(cancel|cancelled|annule|annuler|annulez)\b")
_NEGATION = re.compile(r"\b(don t|do not|dont|not|ne|pas|never)\b")

# Longer messages are requests, not commands ("cancel that and send me ...").
_MAX_COMMAND_WORDS = 8


@dataclass(frozen=True)
class ConfirmIntent:
    quote_number: int | None


@dataclass(frozen=True)
class CancelIntent:
    pass


Intent = ConfirmIntent | CancelIntent


def normalize(text: str) -> str:
    """Lower-case, strip accents and punctuation: "Je confirme le devis n°2 !" ->
    "je confirme le devis n 2"."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    without_accents = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(re.sub(r"[^a-z0-9#]+", " ", without_accents).split())


def _to_int(token: str) -> int:
    return int(token) if token.isdigit() else _NUMBER_WORDS[token]


def detect_intent(text: str) -> Intent | None:
    normalized = normalize(text)
    if not normalized or len(normalized.split()) > _MAX_COMMAND_WORDS:
        return None
    if _NEGATION.search(normalized):
        return None
    if _CONFIRM.search(normalized):
        match = _QUOTE_NUMBER.search(normalized) or _CONFIRM_NUMBER.search(normalized)
        return ConfirmIntent(_to_int(match.group(1)) if match else None)
    if _CANCEL.search(normalized):
        return CancelIntent()
    return None
