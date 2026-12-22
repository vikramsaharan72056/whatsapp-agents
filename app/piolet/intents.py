"""Fixed rules for the two messages that change an order's state.

Confirming and cancelling are not left to the LLM: a misread here would place
or drop an order. The rules cover typed text and voice transcripts
("I confirm quote two."), in English and French, and clear agreement ("yes",
"ok", "oui", 👍; not "thanks") when the customer has just been shown a quote. Anything else
goes to the agent, which cannot confirm or cancel.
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
# A negation only counts when it governs the command verb: "don't confirm",
# "je ne confirme pas". "No, cancel it, I don't need it" is still a cancel.
_NEGATION = re.compile(r"\b(don t|do not|dont|not|ne|n|pas|never|jamais)\b")
_NEGATION_WINDOW = 3

# Plain agreement ("yes", "ok go ahead", "oui d'accord", 👍). It confirms only
# when the last thing the customer was shown is a quote to confirm; anywhere
# else "yes" is just an answer and goes to the agent.
#
# Only clear agreement counts. Politeness and reactions ("thanks", "merci",
# "great", "perfect") are not an order: a customer thanking us for a quote has
# not confirmed it. They are allowed next to an agreement word ("yes please",
# "oui merci"), never on their own.
_AGREE = (
    r"yes|yeah|yep|yup|ok|okay|sure|go ahead|go for it|do it|deal|agreed|"
    r"oui|ouais|d accord|c est bon|vas y|allez y"
)
_POLITE = r"please|thanks|thank you|merci|s il vous plait|svp|stp"
_AGREEMENT_ONLY = re.compile(rf"(?:\s*\b(?:{_AGREE}|{_POLITE})\b)+\s*")
_HAS_AGREEMENT = re.compile(rf"\b(?:{_AGREE})\b")
_AFFIRM_EMOJI = frozenset("👍")
_EMOJI_NOISE = frozenset("🏻🏼🏽🏾🏿\ufe0f !.")

# Longer messages are requests, not commands ("cancel that and send me ...").
_MAX_COMMAND_WORDS = 10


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


def _negated(normalized: str, verb: re.Match[str]) -> bool:
    before = normalized[: verb.start()].split()[-_NEGATION_WINDOW:]
    after = normalized[verb.end() :].split()[:2]
    if _NEGATION.search(" ".join(before)):
        return True
    return "pas" in after or "jamais" in after  # "je confirme pas"


def is_affirmation(text: str) -> bool:
    stripped = text.strip()
    if stripped and all(ch in _AFFIRM_EMOJI or ch in _EMOJI_NOISE for ch in stripped):
        return any(ch in _AFFIRM_EMOJI for ch in stripped)
    normalized = normalize(text)
    return (
        _AGREEMENT_ONLY.fullmatch(normalized) is not None
        and _HAS_AGREEMENT.search(normalized) is not None
    )


def detect_intent(text: str, *, awaiting_confirmation: bool = False) -> Intent | None:
    """``awaiting_confirmation``: the last message the customer received asked
    them to confirm the open quote, so a plain "yes" confirms it."""
    if awaiting_confirmation and is_affirmation(text):
        return ConfirmIntent(None)
    normalized = normalize(text)
    if not normalized or len(normalized.split()) > _MAX_COMMAND_WORDS:
        return None
    confirm = _CONFIRM.search(normalized)
    if confirm:
        if _negated(normalized, confirm):
            return None
        match = _QUOTE_NUMBER.search(normalized) or _CONFIRM_NUMBER.search(normalized)
        return ConfirmIntent(_to_int(match.group(1)) if match else None)
    cancel = _CANCEL.search(normalized)
    if cancel and not _negated(normalized, cancel):
        return CancelIntent()
    return None
