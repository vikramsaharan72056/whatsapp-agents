"""Twilio transport: webhook signature, parsing, routing, and the client's requests."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import parse_qs, urlencode

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.common.errors import PermanentError
from app.config import Settings, WhatsAppTransport
from app.container import build_container
from app.db import Database
from app.main import create_app
from app.whatsapp.twilio import (
    MediaLinks,
    TwilioWhatsAppClient,
    compute_signature,
    is_valid_signature,
    parse_incoming_message,
)
from tests.conftest import JEAN, ROOT, RecordingWhatsApp, ScriptedChatModel

AUTH_TOKEN = "twilio-test-token"
PUBLIC_URL = "https://demo.example.com"
WEBHOOK_URL = f"{PUBLIC_URL}/twilio/webhook"
SANDBOX = "+14155238886"
MM = "MM" + "a" * 32
ME = "ME" + "b" * 32
LAB_JEAN = ROOT / "samples" / "lab_results" / "lab-jean-dupont.pdf"


def form(sender: str, sid: str, body: str = "", media_type: str | None = None) -> dict[str, str]:
    fields = {
        "SmsMessageSid": sid,
        "MessageSid": sid,
        "AccountSid": "AC" + "0" * 32,
        "From": f"whatsapp:+{sender}",
        "To": f"whatsapp:{SANDBOX}",
        "WaId": sender,
        "ProfileName": "Patient",
        "Body": body,
        "NumMedia": "1" if media_type else "0",
        "SmsStatus": "received",
    }
    if media_type:
        fields["MediaContentType0"] = media_type
        fields["MediaUrl0"] = (
            f"https://api.twilio.com/2010-04-01/Accounts/AC{'0' * 32}/Messages/{MM}/Media/{ME}"
        )
    return fields


def post_twilio(
    client: TestClient, fields: dict[str, str], token: str = AUTH_TOKEN
) -> httpx.Response:
    return client.post(
        "/twilio/webhook",
        content=urlencode(fields).encode(),
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Twilio-Signature": compute_signature(token, WEBHOOK_URL, list(fields.items())),
        },
    )


@pytest.fixture
def twilio_settings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={
            "whatsapp_transport": WhatsAppTransport.TWILIO,
            "twilio_account_sid": "AC" + "0" * 32,
            "twilio_auth_token": SecretStr(AUTH_TOKEN),
            "public_base_url": PUBLIC_URL,
            "piolet_phone_number_id": "",
            "doctor_phone_number_id": SANDBOX,
        }
    )


@pytest.fixture
def doctor_client(
    twilio_settings: Settings, db: Database, whatsapp: RecordingWhatsApp
) -> Iterator[TestClient]:
    container = build_container(
        twilio_settings, db=db, whatsapp=whatsapp, chat_model=ScriptedChatModel({})
    )
    with TestClient(create_app(twilio_settings, container)) as client:
        yield client


# -- signature ---------------------------------------------------------------------


def test_signature_matches_twilios_published_example() -> None:
    # Twilio's documentation example; the value was checked against Twilio's
    # own Python library (twilio.request_validator.RequestValidator).
    params = [
        ("CallSid", "CA1234567890ABCDE"),
        ("Caller", "+12349013030"),
        ("Digits", "1234"),
        ("From", "+12349013030"),
        ("To", "+18005551212"),
    ]
    url = "https://mycompany.com/myapp.php?foo=1&bar=2"
    assert compute_signature("12345", url, params) == "0/KCTR6DLpKmkAf8muzZqo1nDgQ="


def test_signature_rejects_tampering() -> None:
    params = [("Body", "I confirm quote 2"), ("From", "whatsapp:+33612345678")]
    good = compute_signature(AUTH_TOKEN, WEBHOOK_URL, params)
    assert is_valid_signature(AUTH_TOKEN, WEBHOOK_URL, params, good)
    assert not is_valid_signature(AUTH_TOKEN, WEBHOOK_URL, [*params[:1], ("From", "x")], good)
    assert not is_valid_signature(
        AUTH_TOKEN, "https://other.example.com/twilio/webhook", params, good
    )
    assert not is_valid_signature(AUTH_TOKEN, WEBHOOK_URL, params, None)


# -- parsing -----------------------------------------------------------------------


def test_text_voice_and_pdf_are_parsed_like_meta_messages() -> None:
    text = parse_incoming_message(list(form(JEAN, "SM1", body="hello").items()))
    assert text is not None
    assert (text.wamid, text.from_phone, text.business_phone_number_id) == (
        "SM1",
        JEAN,
        "14155238886",
    )
    assert (text.message_type, text.text, text.media_id) == ("text", "hello", None)

    voice = parse_incoming_message(list(form(JEAN, "SM2", media_type="audio/ogg").items()))
    assert voice is not None
    assert (voice.message_type, voice.media_id, voice.text) == ("audio", f"{MM}/{ME}", None)

    pdf = parse_incoming_message(list(form(JEAN, "SM3", media_type="application/pdf").items()))
    assert pdf is not None
    assert (pdf.message_type, pdf.media_mime_type) == ("document", "application/pdf")


def test_status_callback_is_not_a_message() -> None:
    status = [("MessageSid", "SM1"), ("MessageStatus", "delivered"), ("To", "whatsapp:+1")]
    assert parse_incoming_message([*status, ("From", "whatsapp:+2")]) is None


# -- webhook, end to end -----------------------------------------------------------


def test_lab_result_over_twilio_gets_the_prescription_once(
    doctor_client: TestClient, twilio_settings: Settings, whatsapp: RecordingWhatsApp
) -> None:
    media = twilio_settings.console_media_dir / MM / ME
    media.parent.mkdir(parents=True)
    shutil.copyfile(LAB_JEAN, media)

    response = post_twilio(doctor_client, form(JEAN, "SM1", media_type="application/pdf"))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/xml")
    assert [(to, name) for to, name, _ in whatsapp.documents] == [(JEAN, "rx-jean-dupont.pdf")]

    # Twilio retries a webhook that timed out: same MessageSid, nothing new.
    post_twilio(doctor_client, form(JEAN, "SM1", media_type="application/pdf"))
    assert len(whatsapp.documents) == 1


def test_unsigned_or_wrongly_signed_twilio_requests_are_rejected(
    doctor_client: TestClient, whatsapp: RecordingWhatsApp
) -> None:
    fields = form(JEAN, "SM1", body="hello")
    assert post_twilio(doctor_client, fields, token="not-the-token").status_code == 401
    unsigned = doctor_client.post(
        "/twilio/webhook",
        content=urlencode(fields).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert unsigned.status_code == 401
    assert whatsapp.sent == []


def test_meta_webhook_is_not_exposed_with_twilio(doctor_client: TestClient) -> None:
    assert doctor_client.post("/webhook", json={}).status_code in (404, 405)


def test_twilio_settings_are_required() -> None:
    with pytest.raises(ValueError, match="TWILIO_AUTH_TOKEN"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            whatsapp_transport=WhatsAppTransport.TWILIO,
            twilio_account_sid="AC1",
            public_base_url=PUBLIC_URL,
            piolet_phone_number_id=SANDBOX,
        )


# -- media links -------------------------------------------------------------------


def test_media_links_serve_only_signed_unexpired_files(
    doctor_client: TestClient, tmp_path: Path
) -> None:
    pdf = tmp_path / "rx.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")
    links = MediaLinks.from_auth_token(AUTH_TOKEN, PUBLIC_URL)

    url = links.url_for(pdf)
    path = url.removeprefix(PUBLIC_URL)
    response = doctor_client.get(path)
    assert response.status_code == 200
    assert response.content == b"%PDF-1.4 test"

    token = path.split("/")[3]
    assert links.resolve(token, "rx.pdf") == pdf.resolve()
    assert links.resolve(token, "other.pdf") is None
    assert links.resolve(token[:-1] + "0", "rx.pdf") is None
    assert links.resolve(token, "rx.pdf", now=10**12) is None
    other_key = MediaLinks.from_auth_token("another-token", PUBLIC_URL)
    assert other_key.resolve(token, "rx.pdf") is None
    assert doctor_client.get("/twilio/media/abc.1.def/rx.pdf").status_code == 404


# -- client requests ---------------------------------------------------------------


def test_client_sends_text_and_documents_through_the_messages_api(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(201, json={"sid": f"SM{len(requests)}"})

    pdf = tmp_path / "rx.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    client = TwilioWhatsAppClient(
        account_sid="AC1",
        auth_token=AUTH_TOKEN,
        media_links=MediaLinks.from_auth_token(AUTH_TOKEN, PUBLIC_URL),
        transport=httpx.MockTransport(handler),
    )

    assert client.send_text(SANDBOX, JEAN, "Quote 1") == "SM1"
    assert client.send_document(SANDBOX, JEAN, pdf, "rx.pdf", "Your prescription") == "SM2"

    text, document = (parse_qs(r.content.decode()) for r in requests)
    assert str(requests[0].url) == "https://api.twilio.com/2010-04-01/Accounts/AC1/Messages.json"
    assert text == {
        "From": ["whatsapp:+14155238886"],
        "To": [f"whatsapp:+{JEAN}"],
        "Body": ["Quote 1"],
    }
    assert document["Body"] == ["Your prescription"]
    assert document["MediaUrl"][0].startswith(f"{PUBLIC_URL}/twilio/media/")
    assert document["MediaUrl"][0].endswith("/rx.pdf")
    assert requests[0].headers["Authorization"].startswith("Basic ")


def test_client_downloads_only_twilio_media(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/2010-04-01/Accounts/AC1/Messages/{MM}/Media/{ME}"
        return httpx.Response(200, content=b"OggS")

    client = TwilioWhatsAppClient(
        account_sid="AC1",
        auth_token=AUTH_TOKEN,
        media_links=MediaLinks.from_auth_token(AUTH_TOKEN, PUBLIC_URL),
        transport=httpx.MockTransport(handler),
    )
    assert client.download_media(f"{MM}/{ME}") == b"OggS"
    with pytest.raises(PermanentError):
        client.download_media("https://attacker.example.com/steal")
