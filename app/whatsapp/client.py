"""Outbound WhatsApp calls.

Three implementations share one interface:

* ``MetaWhatsAppClient`` talks to the WhatsApp Cloud API.
* ``TwilioWhatsAppClient`` (in ``twilio.py``) talks to Twilio's WhatsApp API.
* ``ConsoleWhatsAppClient`` sends nothing; it logs the message and reads
  "downloaded" media from a local folder. It lets the whole app run end to end
  without a Meta account (tests, the simulator).
"""

from __future__ import annotations

import logging
import mimetypes
import uuid
from pathlib import Path
from typing import Any, Protocol

import httpx
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from app.common.errors import (
    PermanentError,
    TransientError,
    classify_http_status,
    transport_error,
)
from app.common.logging import log_event

logger = logging.getLogger(__name__)

SERVICE = "whatsapp"

retry_transient = retry(
    retry=retry_if_exception_type(TransientError),
    stop=stop_after_attempt(4),
    wait=wait_exponential_jitter(multiplier=0.5, max=8),
    reraise=True,
)


class WhatsAppClient(Protocol):
    def send_text(self, phone_number_id: str, to: str, body: str) -> str: ...

    def send_document(
        self, phone_number_id: str, to: str, file_path: Path, filename: str, caption: str | None
    ) -> str: ...

    def download_media(self, media_id: str) -> bytes: ...


class MetaWhatsAppClient:
    def __init__(
        self, *, base_url: str, api_version: str, access_token: str, timeout_seconds: float = 20.0
    ) -> None:
        self._base = f"{base_url.rstrip('/')}/{api_version}"
        self._http = httpx.Client(
            timeout=timeout_seconds,
            headers={"Authorization": f"Bearer {access_token}"},
        )

    # -- public API -------------------------------------------------------------

    def send_text(self, phone_number_id: str, to: str, body: str) -> str:
        return self._send_message(
            phone_number_id,
            {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": to,
                "type": "text",
                "text": {"preview_url": False, "body": body},
            },
        )

    def send_document(
        self, phone_number_id: str, to: str, file_path: Path, filename: str, caption: str | None
    ) -> str:
        media_id = self._upload_media(phone_number_id, file_path)
        document: dict[str, Any] = {"id": media_id, "filename": filename}
        if caption:
            document["caption"] = caption
        return self._send_message(
            phone_number_id,
            {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": to,
                "type": "document",
                "document": document,
            },
        )

    @retry_transient
    def download_media(self, media_id: str) -> bytes:
        # Two steps: the media ID resolves to a short-lived URL, which needs the
        # same bearer token.
        meta = self._request("GET", f"{self._base}/{media_id}")
        url = meta.json().get("url")
        if not url:
            raise PermanentError(SERVICE, "media lookup returned no url")
        return self._request("GET", url).content

    # -- internals ------------------------------------------------------------------

    @retry_transient
    def _send_message(self, phone_number_id: str, payload: dict[str, Any]) -> str:
        # Not idempotent: a failure after the request left is DeliveryUnknown,
        # not retried, so a timeout cannot turn into a second message.
        response = self._request(
            "POST", f"{self._base}/{phone_number_id}/messages", idempotent=False, json=payload
        )
        messages = response.json().get("messages") or [{}]
        message_id = messages[0].get("id")
        if not message_id:
            raise PermanentError(SERVICE, "send returned no message id")
        return str(message_id)

    @retry_transient
    def _upload_media(self, phone_number_id: str, file_path: Path) -> str:
        mime = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        with file_path.open("rb") as fh:
            response = self._request(
                "POST",
                f"{self._base}/{phone_number_id}/media",
                data={"messaging_product": "whatsapp", "type": mime},
                files={"file": (file_path.name, fh, mime)},
            )
        media_id = response.json().get("id")
        if not media_id:
            raise PermanentError(SERVICE, "media upload returned no id")
        return str(media_id)

    def _request(
        self, method: str, url: str, *, idempotent: bool = True, **kwargs: Any
    ) -> httpx.Response:
        try:
            response = self._http.request(method, url, **kwargs)
        except httpx.TransportError as exc:
            raise transport_error(SERVICE, exc, idempotent=idempotent) from exc
        if response.is_success:
            return response
        # Meta's error body can echo the request (phone numbers, text), so only
        # the status and Meta's numeric error code are kept.
        code = _meta_error_code(response)
        log_event(
            logger,
            logging.WARNING,
            "whatsapp.api_error",
            status_code=response.status_code,
            reason=code,
        )
        raise classify_http_status(
            SERVICE, response.status_code, f"HTTP {response.status_code} (meta code {code})"
        )


def _meta_error_code(response: httpx.Response) -> str:
    try:
        return str(response.json().get("error", {}).get("code", "unknown"))
    except ValueError:
        return "unparseable"


class ConsoleWhatsAppClient:
    """Local stand-in for the Cloud API. Messages are only logged; the
    caller still stores them in ``outbound_message``."""

    def __init__(self, media_dir: Path) -> None:
        self._media_dir = media_dir

    def send_text(self, phone_number_id: str, to: str, body: str) -> str:
        message_id = f"console-{uuid.uuid4().hex[:12]}"
        log_event(
            logger,
            logging.INFO,
            "whatsapp.console_send",
            phone=to,
            message_type="text",
            transport="console",
        )
        return message_id

    def send_document(
        self, phone_number_id: str, to: str, file_path: Path, filename: str, caption: str | None
    ) -> str:
        if not file_path.is_file():
            raise PermanentError(SERVICE, "document to send does not exist")
        log_event(
            logger,
            logging.INFO,
            "whatsapp.console_send",
            phone=to,
            message_type="document",
            transport="console",
        )
        return f"console-{uuid.uuid4().hex[:12]}"

    def download_media(self, media_id: str) -> bytes:
        # Media IDs are file names in the media folder; refuse anything that
        # would escape it.
        candidate = (self._media_dir / media_id).resolve()
        if self._media_dir.resolve() not in candidate.parents or not candidate.is_file():
            raise PermanentError(SERVICE, "console media not found")
        return candidate.read_bytes()
