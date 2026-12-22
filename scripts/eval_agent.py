"""Evaluate the PIOLET agent against the real LLM.

Unit tests script the LLM; this runs the real model (whatever LLM_* points to)
through realistic conversations several times and reports a pass rate. Each
run uses a fresh database, so cases do not affect each other.

    uv run python scripts/eval_agent.py            # 3 runs per case
    uv run python scripts/eval_agent.py --runs 5 --case brief
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.common.logging import configure_logging
from app.config import Settings
from app.container import build_container
from app.speech.transcriber import Transcriber, build_transcriber
from app.whatsapp.client import ConsoleWhatsAppClient
from app.whatsapp.payload import IncomingMessage

NUMBER_ID = "eval-piolet"
ROOT = Path(__file__).resolve().parents[1]
_transcriber: Transcriber | None = None


def transcriber() -> Transcriber:
    """One speech model for the whole run: loading it takes seconds."""
    global _transcriber
    if _transcriber is None:
        _transcriber = build_transcriber("small", "auto")
    return _transcriber


Check = Callable[[str], bool]


def has_total(amount: str) -> Check:
    return lambda reply: f"Total to pay: €{amount}." in reply


def is_question(reply: str) -> bool:
    return "Total to pay" not in reply and "?" in reply


def mentions(*words: str) -> Check:
    return lambda reply: all(word.lower() in reply.lower() for word in words)


def confirmed(reply: str) -> bool:
    return "Your order is confirmed!" in reply


@dataclass(frozen=True)
class Case:
    name: str
    turns: list[tuple[str, Check]]


CASES = [
    Case(
        "brief",
        [
            ("I need seven square metres of standard boards.", has_total("27.60")),
            ("No, actually, five large-format moisture-resistant boards.", has_total("74.00")),
            ("I confirm quote 2.", confirmed),
        ],
    ),
    Case(
        "paraphrase_area",
        [
            ("Hi, can I get 7 m2 of standard plasterboard?", has_total("27.60")),
        ],
    ),
    Case(
        "compact_area",
        [
            (
                "I need 10 square meters of the compact moisture resistant boards",
                has_total("62.30"),
            ),
        ],
    ),
    Case("pieces", [("3 standard boards please", has_total("27.60"))]),
    Case("french", [("Il me faut 6 m² de plaques standard", has_total("18.40"))]),
    Case(
        "ambiguous_then_clarified",
        [
            ("I need 4 moisture resistant boards", is_question),
            ("the large format ones", has_total("59.20")),
        ],
    ),
    # Answering the ambiguity question with "the compact one": "one" is not a
    # board count, the 7 m² from the first message still applies (5 boards).
    Case(
        "ambiguous_area_then_one",
        [
            ("I need 7 square metres of moisture-resistant boards", is_question),
            ("the compact one", has_total("44.50")),
        ],
    ),
    # A plain "yes" right after a quote confirms it (fixed rule, not the model).
    Case(
        "yes_confirms",
        [
            ("5 standard boards please", has_total("46.00")),
            ("Yes", confirmed),
        ],
    ),
    # Thanking for a quote is not an order: nothing is confirmed, and the
    # model's reply must not claim otherwise.
    Case(
        "thanks_is_not_an_order",
        [
            ("5 standard boards please", has_total("46.00")),
            ("thanks", lambda reply: not confirmed(reply) and "Reservation" not in reply),
        ],
    ),
    # "large" here is about the quantity, not the large-format board.
    Case(
        "large_quantity_of_standard",
        [("I need a large quantity of standard boards, 30 of them", has_total("276.00"))],
    ),
    Case(
        "stock_limit",
        [
            ("20 large-format moisture-resistant boards", mentions("12")),
        ],
    ),
    # The brief again, as voice notes (real speech-to-text). This is the case
    # that exposed the model imitating an earlier quote in prose.
    Case(
        "brief_voice",
        [
            ("voice:samples/voice/voice-1.wav", has_total("27.60")),
            ("voice:samples/voice/voice-2.wav", has_total("74.00")),
            ("voice:samples/voice/voice-3.wav", confirmed),
        ],
    ),
    Case(
        "change_then_cancel",
        [
            ("5 compact moisture-resistant boards", has_total("44.50")),
            ("Cancel", mentions("cancelled")),
        ],
    ),
]


class Recorder(ConsoleWhatsAppClient):
    def __init__(self) -> None:
        super().__init__(ROOT)
        self.replies: list[str] = []

    def send_text(self, phone_number_id: str, to: str, body: str) -> str:
        self.replies.append(body)
        return super().send_text(phone_number_id, to, body)


def run_case(case: Case, run: int) -> tuple[bool, list[str]]:
    with tempfile.TemporaryDirectory() as tmp:
        settings = Settings(
            database_url=f"sqlite:///{Path(tmp).as_posix()}/eval.db",
            piolet_phone_number_id=NUMBER_ID,
            log_level="ERROR",
        )
        recorder = Recorder()
        container = build_container(settings, whatsapp=recorder, transcriber=transcriber())
        transcript: list[str] = []
        try:
            for index, (text, check) in enumerate(case.turns):
                voice = text.removeprefix("voice:") if text.startswith("voice:") else None
                message = IncomingMessage(
                    wamid=f"eval.{case.name}.{run}.{index}",
                    business_phone_number_id=NUMBER_ID,
                    from_phone="33600000000",
                    message_type="audio" if voice else "text",
                    text=None if voice else text,
                    media_id=voice,
                    media_mime_type="audio/wav" if voice else None,
                    media_filename=None,
                    sent_at=None,
                )
                for inbound_id in container.inbox.record([message]):
                    container.inbox.process(inbound_id)
                reply = recorder.replies[-1] if recorder.replies else ""
                ok = check(reply)
                transcript.append(
                    f"    {'✓' if ok else '✗'} {text}\n      -> "
                    + reply.replace("\n", "\n         ")
                )
                if not ok:
                    return False, transcript
            return True, transcript
        finally:
            container.db.engine.dispose()


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--case", action="append", help="only these cases")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    configure_logging("ERROR")

    cases = [c for c in CASES if not args.case or c.name in args.case]
    passed = total = 0
    started = time.monotonic()
    for case in cases:
        results = []
        for run in range(args.runs):
            ok, transcript = run_case(case, run)
            results.append(ok)
            if args.verbose or not ok:
                print(f"  [{case.name} run {run + 1}] {'PASS' if ok else 'FAIL'}")
                print("\n".join(transcript))
        passed += sum(results)
        total += len(results)
        print(f"{case.name:28} {sum(results)}/{len(results)}")
    print(
        f"\nTOTAL {passed}/{total} ({100 * passed / total:.0f}%) "
        f"in {time.monotonic() - started:.0f}s"
    )


if __name__ == "__main__":
    main()
