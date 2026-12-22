"""WhatsApp through Twilio (the free WhatsApp Sandbox, or a Twilio sender).

Twilio differs from Meta's Cloud API in four ways, all handled here so the
rest of the service sees the same ``IncomingMessage`` and ``WhatsAppClient``:

* The webhook is form-encoded, one message per request, and is signed with
  ``X-Twilio-Signature``: base64 HMAC-SHA1, keyed with the auth token, over the
  public URL Twilio called followed by every parameter name and value, sorted.
* Senders are ``whatsapp:+<number>``. They are reduced to digits, the format
  Meta uses, so the doctor registry matches either transport.
* Incoming media is fetched from Twilio's API with the account credentials.
  Only Twilio media IDs are accepted, so the credentials never go to another
  host.
* Outgoing documents are not uploaded: Twilio downloads them from a public
  URL. ``MediaLinks`` gives each document a URL signed by this service that
  expires after a few minutes; the app serves only those.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote

import httpx

from app.common.errors import PermanentError, classify_http_status, transport_error
from app.common.logging import log_event
from app.whatsapp.client import retry_transient
from app.whatsapp.payload import IncomingMessage

logger = logging.getLogger(__name__)

SERVICE = "twilio"
WHATSAPP_PREFIX = "whatsapp:"

# Twilio SIDs: two letters and 32 hex digits. A media ID here is
# "<message SID>/<media SID>", taken from the media URL in the webhook.
_MEDIA_URL = re.compile(r"/Messages/(MM[0-9a-f]{32})/Media/(ME[0-9a-f]{32})$")
_MEDIA_ID = re.compile(r"^MM[0-9a-f]{32}/ME[0-9a-f]{32}$")


def digits_only(number: str) -> str:
    """``whatsapp:+33 6 12…`` -> ``33612…``: the form Meta uses for numbers."""
    return re.sub(r"\D", "", number.removeprefix(WHATSAPP_PREFIX))


# -- signature ---------------------------------------------------------------------


def compute_signature(auth_token: str, url: str, params: list[tuple[str, str]]) -> str:
    payload = url + "".join(name + value for name, value in sorted(params))
    digest = hmac.new(auth_token.encode(), payload.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def is_valid_signature(
    auth_token: str, url: str, params: list[tuple[str, str]], header_value: str | None
) -> bool:
    """The URL must be the public one Twilio called (behind a tunnel or load
    balancer the server sees a different one), so it comes from settings."""
    if not auth_token or not header_value:
        return False
    return hmac.compare_digest(compute_signature(auth_token, url, params), header_value)


def parse_form(raw_body: bytes) -> list[tuple[str, str]]:
    return parse_qsl(raw_body.decode("utf-8"), keep_blank_values=True)


# -- incoming ----------------------------------------------------------------------


def parse_incoming_message(params: list[tuple[str, str]]) -> IncomingMessage | None:
    """One Twilio webhook is one message. Returns None for requests that carry
    no customer message (status callbacks)."""
    form = dict(params)
    sid = form.get("MessageSid") or form.get("SmsMessageSid")
    sender = form.get("WaId") or form.get("From", "")
    receiver = form.get("To", "")
    if not sid or not sender or not receiver or ("MessageStatus" in form and "Body" not in form):
        return None

    media_id = mime = None
    message_type = "text"
    if int(form.get("NumMedia", "0") or 0) > 0:
        # A WhatsApp message carries at most one attachment.
        mime = form.get("MediaContentType0") or None
        match = _MEDIA_URL.search(form.get("MediaUrl0", ""))
        media_id = f"{match.group(1)}/{match.group(2)}" if match else None
        message_type = _message_type(mime)
    body = form.get("Body") or None
    return IncomingMessage(
        wamid=sid,
        business_phone_number_id=digits_only(receiver),
        from_phone=digits_only(sender),
        message_type=message_type,
        text=body,
        media_id=media_id,
        media_mime_type=mime,
        media_filename=None,  # Twilio does not pass the original file name
        sent_at=None,
    )


def _message_type(mime: str | None) -> str:
    kind = (mime or "").split("/", 1)[0]
    if kind == "audio":
        return "audio"
    if kind == "application" or mime == "text/plain":
        return "document"
    return kind or "unknown"  # image, video, ...: answered as unsupported


# -- outgoing documents ------------------------------------------------------------


@dataclass(frozen=True)
class MediaLinks:
    """Short-lived public URLs for documents Twilio must download.

    Token: ``<base64 path>.<expiry>.<HMAC>``. Nobody can make one for a file
    the service did not choose to send, and each stops working after ``ttl``.
    """

    secret: bytes
    public_base_url: str
    ttl_seconds: int = 900

    PATH = "/twilio/media"

    @classmethod
    def from_auth_token(cls, auth_token: str, public_base_url: str) -> MediaLinks:
        key = hmac.new(auth_token.encode(), b"media-links", hashlib.sha256).digest()
        return cls(secret=key, public_base_url=public_base_url.rstrip("/"))

    def url_for(self, file_path: Path, now: float | None = None) -> str:
        expires = int((now or time.time()) + self.ttl_seconds)
        path_b64 = base64.urlsafe_b64encode(str(file_path.resolve()).encode()).decode()
        token = f"{path_b64}.{expires}.{self._sign(path_b64, expires)}"
        return f"{self.public_base_url}{self.PATH}/{token}/{quote(file_path.name)}"

    def resolve(self, token: str, filename: str, now: float | None = None) -> Path | None:
        try:
            path_b64, expires_text, signature = token.split(".")
            expires = int(expires_text)
            path = Path(base64.urlsafe_b64decode(path_b64.encode()).decode())
        except ValueError:
            return None
        if not hmac.compare_digest(signature, self._sign(path_b64, expires)):
            return None
        if expires < (now or time.time()) or path.name != filename or not path.is_file():
            return None
        return path

    def _sign(self, path_b64: str, expires: int) -> str:
        message = f"{path_b64}.{expires}".encode()
        return hmac.new(self.secret, message, hashlib.sha256).hexdigest()


# -- client ------------------------------------------------------------------------


class TwilioWhatsAppClient:
    def __init__(
        self,
        *,
        account_sid: str,
        auth_token: str,
        media_links: MediaLinks,
        base_url: str = "https://api.twilio.com",
        timeout_seconds: float = 20.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._account = f"{base_url.rstrip('/')}/2010-04-01/Accounts/{account_sid}"
        self._media_links = media_links
        self._http = httpx.Client(
            timeout=timeout_seconds, auth=(account_sid, auth_token), transport=transport
        )

    def send_text(self, phone_number_id: str, to: str, body: str) -> str:
        return self._send({"From": _address(phone_number_id), "To": _address(to), "Body": body})

    def send_document(
        self, phone_number_id: str, to: str, file_path: Path, filename: str, caption: str | None
    ) -> str:
        if not file_path.is_file():
            raise PermanentError(SERVICE, "document to send does not exist")
        form = {
            "From": _address(phone_number_id),
            "To": _address(to),
            "MediaUrl": self._media_links.url_for(file_path),
        }
        if caption:
            form["Body"] = caption
        return self._send(form)

    @retry_transient
    def download_media(self, media_id: str) -> bytes:
        if not _MEDIA_ID.match(media_id):
            raise PermanentError(SERVICE, "not a Twilio media id")
        message_sid, media_sid = media_id.split("/")
        url = f"{self._account}/Messages/{message_sid}/Media/{media_sid}"
        # Twilio answers with a redirect to its storage; httpx drops the
        # credentials when the redirect leaves api.twilio.com.
        return self._request("GET", url, follow_redirects=True).content

    @retry_transient
    def _send(self, form: dict[str, str]) -> str:
        # Not idempotent: see MetaWhatsAppClient._send_message.
        response = self._request(
            "POST", f"{self._account}/Messages.json", idempotent=False, data=form
        )
        sid = response.json().get("sid")
        if not sid:
            raise PermanentError(SERVICE, "send returned no message sid")
        return str(sid)

    def _request(
        self, method: str, url: str, *, idempotent: bool = True, **kwargs: Any
    ) -> httpx.Response:
        try:
            response = self._http.request(method, url, **kwargs)
        except httpx.TransportError as exc:
            raise transport_error(SERVICE, exc, idempotent=idempotent) from exc
        if response.is_success:
            return response
        # Twilio's error body can repeat the numbers; keep only its error code.
        code = _twilio_error_code(response)
        log_event(
            logger,
            logging.WARNING,
            "twilio.api_error",
            status_code=response.status_code,
            reason=code,
        )
        raise classify_http_status(
            SERVICE, response.status_code, f"HTTP {response.status_code} (twilio code {code})"
        )


def _address(number: str) -> str:
    return f"{WHATSAPP_PREFIX}+{digits_only(number)}"


def _twilio_error_code(response: httpx.Response) -> str:
    try:
        return str(response.json().get("code", "unknown"))
    except ValueError:
        return "unparseable"
