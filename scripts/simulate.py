"""Play a WhatsApp conversation against a running server.

Sends each message as the webhook payload Meta would send (signed with
WHATSAPP_APP_SECRET when set), then prints the replies the server produced.
Needs the server in console transport, which exposes GET /dev/outbox.

    uv run python scripts/simulate.py                       # the brief's PIOLET scenario
    uv run python scripts/simulate.py "5 compact boards" "Cancel"
    uv run python scripts/simulate.py --voice samples/voice/voice-1.wav
    uv run python scripts/simulate.py --doctor --sender 33612345678 \
        --document samples/lab_results/lab-jean-dupont.pdf

``--voice FILE`` sends FILE as a voice note: it is copied into the console
media folder and referenced by name, the way Meta references media by ID.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
import uuid
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.whatsapp.signature import compute_signature

BRIEF_SCENARIO = [
    "I need seven square metres of standard boards.",
    "No, actually, five large-format moisture-resistant boards.",
    "I confirm quote 2.",
]


def envelope(phone_number_id: str, sender: str, message: dict[str, object]) -> dict[str, object]:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "simulator",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": "simulator",
                                "phone_number_id": phone_number_id,
                            },
                            "contacts": [{"wa_id": sender, "profile": {"name": "Simulator"}}],
                            "messages": [
                                {
                                    "from": sender,
                                    "id": f"wamid.sim.{uuid.uuid4().hex}",
                                    "timestamp": str(int(time.time())),
                                    **message,
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # Windows consoles default to cp1252
    parser = argparse.ArgumentParser()
    parser.add_argument("messages", nargs="*", help="text messages (default: the brief's scenario)")
    parser.add_argument(
        "--voice", action="append", default=[], help="audio file to send as a voice note"
    )
    parser.add_argument("--document", action="append", default=[], help="PDF to send as a document")
    parser.add_argument(
        "--doctor", action="store_true", help="send to the doctor's number instead of PIOLET's"
    )
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--sender", default="33600000000")
    parser.add_argument(
        "--phone-number-id", default=os.getenv("PIOLET_PHONE_NUMBER_ID", "local-piolet")
    )
    parser.add_argument("--media-dir", default=os.getenv("CONSOLE_MEDIA_DIR", "data/media"))
    parser.add_argument("--timeout", type=float, default=180)
    args = parser.parse_args()
    if args.doctor:
        args.phone_number_id = os.getenv("DOCTOR_PHONE_NUMBER_ID", "local-doctor")

    secret = os.getenv("WHATSAPP_APP_SECRET", "")
    steps: list[tuple[str, dict[str, object]]] = []
    for path in args.voice:
        media_dir = Path(args.media_dir)
        media_dir.mkdir(parents=True, exist_ok=True)
        media_id = f"sim-{uuid.uuid4().hex[:8]}{Path(path).suffix}"
        shutil.copyfile(path, media_dir / media_id)
        steps.append(
            (
                f"[voice note: {Path(path).name}]",
                {
                    "type": "audio",
                    "audio": {"id": media_id, "mime_type": "audio/wav", "voice": True},
                },
            )
        )
    for path in args.document:
        media_dir = Path(args.media_dir)
        media_dir.mkdir(parents=True, exist_ok=True)
        media_id = f"sim-{uuid.uuid4().hex[:8]}{Path(path).suffix}"
        shutil.copyfile(path, media_dir / media_id)
        steps.append(
            (
                f"[document: {Path(path).name}]",
                {
                    "type": "document",
                    "document": {
                        "id": media_id,
                        "mime_type": "application/pdf",
                        "filename": Path(path).name,
                    },
                },
            )
        )
    texts = args.messages or ([] if args.voice or args.document else BRIEF_SCENARIO)
    steps += [(text, {"type": "text", "text": {"body": text}}) for text in texts]

    with httpx.Client(base_url=args.url, timeout=30) as http:
        last_id = max(
            [m["id"] for m in http.get("/dev/outbox", params={"phone": args.sender}).json()] or [0]
        )
        for label, message in steps:
            print(f"\n👷 customer: {label}")
            raw = json.dumps(envelope(args.phone_number_id, args.sender, message)).encode()
            headers = {"Content-Type": "application/json"}
            if secret:
                headers["X-Hub-Signature-256"] = compute_signature(secret, raw)
            started = time.monotonic()
            http.post("/webhook", content=raw, headers=headers).raise_for_status()

            while time.monotonic() - started < args.timeout:
                replies = http.get(
                    "/dev/outbox", params={"phone": args.sender, "after_id": last_id}
                ).json()
                if replies:
                    for reply in replies:
                        print(f"🤖 assistant ({time.monotonic() - started:.1f}s):")
                        if reply["document"]:
                            print(f"   📄 {Path(reply['document']).name}")
                        print("   " + (reply["body"] or "").replace("\n", "\n   "))
                        last_id = reply["id"]
                    break
                time.sleep(0.5)
            else:
                print("   (no reply within the timeout)")


if __name__ == "__main__":
    main()
