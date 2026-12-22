"""Check the WhatsApp Cloud API settings in .env before and after connecting the webhook.

    uv run python scripts/check_whatsapp.py
    uv run python scripts/check_whatsapp.py --waba <WhatsApp Business Account ID>
    uv run python scripts/check_whatsapp.py --waba <ID> --subscribe

With WHATSAPP_TRANSPORT=twilio it checks the Twilio account SID and auth
token instead, and prints the webhook URL to paste into the Sandbox settings.

For each configured Phone number ID: confirms the access token can see it,
prints the number, and prints whether Meta currently lets it send, with
Meta's own reason when it does not (incomplete business profile, payment
method, verification).

With --waba (the "Messaging account ID" on the API Setup page), it also
checks that this app is subscribed to that account's webhooks. Meta does
not always do this when the app is created, and without it no message ever
reaches the webhook. --subscribe adds the subscription.

Sends no WhatsApp message. Never prints the token.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings

LOOKUP_HINTS = {
    190: "the access token is invalid or expired (temporary tokens last 24 hours)",
    100: "this ID is not a Phone number ID this token can see",
    803: "this ID is not a Phone number ID this token can see",
}


def main() -> None:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--waba", help="WhatsApp Business Account ID to check the app link on")
    parser.add_argument(
        "--subscribe", action="store_true", help="subscribe this app to the account's webhooks"
    )
    args = parser.parse_args()
    if args.subscribe and not args.waba:
        parser.error("--subscribe needs --waba")

    try:
        settings = Settings()
    except ValueError as exc:
        sys.exit(f"✗ .env is incomplete:\n{exc}")

    if settings.whatsapp_transport == "twilio":
        sys.exit(check_twilio(settings))

    token = settings.whatsapp_access_token.get_secret_value()
    problems = []
    if settings.whatsapp_transport != "meta":
        problems.append("WHATSAPP_TRANSPORT is not 'meta'")
    for name, value in (
        ("WHATSAPP_ACCESS_TOKEN", token),
        ("WHATSAPP_APP_SECRET", settings.whatsapp_app_secret.get_secret_value()),
        ("WHATSAPP_VERIFY_TOKEN", settings.whatsapp_verify_token.get_secret_value()),
    ):
        if not value:
            problems.append(f"{name} is empty")
    if problems:
        sys.exit("✗ " + "\n✗ ".join(problems))

    base = f"{settings.whatsapp_api_base_url}/{settings.whatsapp_api_version}"
    numbers = {
        "PIOLET_PHONE_NUMBER_ID": settings.piolet_phone_number_id,
        "DOCTOR_PHONE_NUMBER_ID": settings.doctor_phone_number_id,
    }
    ok = True
    with httpx.Client(timeout=15, headers={"Authorization": f"Bearer {token}"}) as http:
        for name, number_id in numbers.items():
            if not number_id:
                print(f"- {name}: not set (that assistant is off)")
                continue
            ok &= check_number(http, base, name, number_id)
        if args.waba:
            ok &= check_app_link(http, base, args.waba, subscribe=args.subscribe)
    print(f"\nGraph API version in use: {settings.whatsapp_api_version}")
    sys.exit(0 if ok else 1)


def check_twilio(settings: Settings) -> int:
    sid = settings.twilio_account_sid
    url = f"{settings.twilio_api_base_url}/2010-04-01/Accounts/{sid}.json"
    auth = (sid, settings.twilio_auth_token.get_secret_value())
    response = httpx.get(url, auth=auth, timeout=15)
    if not response.is_success:
        status = response.status_code
        print(f"✗ Twilio rejected TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN (HTTP {status})")
        return 1
    data = response.json()
    name, state, kind = data.get("friendly_name"), data.get("status"), data.get("type")
    print(f"✓ Twilio account: {name} ({state}, {kind})")
    for name, number in (
        ("PIOLET_PHONE_NUMBER_ID", settings.piolet_phone_number_id),
        ("DOCTOR_PHONE_NUMBER_ID", settings.doctor_phone_number_id),
    ):
        print(f"{'✓' if number else '-'} {name}: {number or 'not set (that assistant is off)'}")
    webhook = settings.public_base_url.rstrip("/") + "/twilio/webhook"
    print(f"\nSandbox settings > 'When a message comes in' (POST): {webhook}")
    return 0


def check_number(http: httpx.Client, base: str, name: str, number_id: str) -> bool:
    response = http.get(
        f"{base}/{number_id}",
        params={"fields": "display_phone_number,verified_name,quality_rating,health_status"},
    )
    if not response.is_success:
        error = _error(response)
        hint = LOOKUP_HINTS.get(error.get("code"), error.get("message", ""))
        print(f"✗ {name}: HTTP {response.status_code}, {hint}")
        return False
    data = response.json()
    print(f"✓ {name}: {data.get('display_phone_number')} ({data.get('verified_name')})")
    health = data.get("health_status") or {}
    if health.get("can_send_message") in (None, "AVAILABLE"):
        print("  ✓ Meta allows sending")
        return True
    # Meta blocks sending at the business or account level (for example an
    # incomplete business profile or a missing payment method) and then
    # answers every send with a bare "(#131005) Access denied".
    print(f"  ✗ Meta says sending is {health['can_send_message']}:")
    for entity in health.get("entities", []):
        if entity.get("can_send_message") == "AVAILABLE":
            continue
        for err in entity.get("errors", []):
            print(f"    - {entity.get('entity_type')}: {err.get('error_description')}")
            if err.get("possible_solution"):
                print(f"      fix: {err['possible_solution']}")
    return False


def check_app_link(http: httpx.Client, base: str, waba_id: str, *, subscribe: bool) -> bool:
    url = f"{base}/{waba_id}/subscribed_apps"
    if subscribe:
        response = http.post(url)
        if not response.is_success:
            print(f"✗ subscribing the app failed: {_error(response).get('message', '')}")
            return False
        print("✓ app subscribed to the account's webhooks")
    response = http.get(url)
    if not response.is_success:
        print(f"✗ cannot read the account's apps: {_error(response).get('message', '')}")
        return False
    names = [
        app.get("whatsapp_business_api_data", {}).get("name", "?")
        for app in response.json().get("data", [])
    ]
    app_name = _app_name(http, base)
    if app_name in names:
        print(f"✓ app '{app_name}' receives this account's webhooks")
        return True
    print(f"✗ app '{app_name}' is not subscribed to account {waba_id} (subscribed: {names})")
    print("  no incoming message will reach the webhook; re-run with --subscribe")
    return False


def _app_name(http: httpx.Client, base: str) -> str:
    response = http.get(f"{base}/app", params={"fields": "name"})
    return str(response.json().get("name", "?")) if response.is_success else "?"


def _error(response: httpx.Response) -> dict[str, Any]:
    try:
        error = response.json().get("error", {})
    except ValueError:
        return {}
    return error if isinstance(error, dict) else {}


if __name__ == "__main__":
    main()
