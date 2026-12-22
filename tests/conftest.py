from __future__ import annotations

import json
import shutil
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.container import Container, build_container
from app.db import Database
from app.llm.client import AssistantTurn, ToolCall
from app.main import create_app
from app.whatsapp.client import ConsoleWhatsAppClient
from app.whatsapp.signature import compute_signature

ROOT = Path(__file__).resolve().parents[1]
APP_SECRET = "test-app-secret"
PIOLET_NUMBER_ID = "111111111111111"
DOCTOR_NUMBER_ID = "222222222222222"
CUSTOMER = "33612345678"
JEAN = "33612345678"  # registry: Jean Dupont, RX-2026-0001
MARIE = "33698765432"  # registry: Marie Martin, RX-2026-0002


class ScriptedChatModel:
    """Fake LLM. For each user message it plays back a fixed list of turns,
    one per call, so a test controls exactly which tools the "model" calls."""

    def __init__(self, script: dict[str, list[AssistantTurn]]) -> None:
        self._script = script
        self.calls: list[list[dict[str, Any]]] = []

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> AssistantTurn:
        self.calls.append(messages)
        last_user = max(
            i
            for i, m in enumerate(messages)
            if m["role"] == "user" and not m["content"].startswith("(system)")
        )
        user_text = messages[last_user]["content"]
        turns_so_far = sum(1 for m in messages[last_user:] if m["role"] == "assistant")
        turns = self._script[user_text]
        return turns[min(turns_so_far, len(turns) - 1)]


def tool(name: str, **arguments: Any) -> AssistantTurn:
    return AssistantTurn(
        content=None, tool_calls=[ToolCall(id=f"call_{name}", name=name, arguments=arguments)]
    )


def say(text: str) -> AssistantTurn:
    return AssistantTurn(content=text)


class RecordingWhatsApp(ConsoleWhatsAppClient):
    def __init__(self, media_dir: Path) -> None:
        super().__init__(media_dir)
        self.sent: list[tuple[str, str]] = []
        self.documents: list[tuple[str, str, str | None]] = []

    def send_text(self, phone_number_id: str, to: str, body: str) -> str:
        self.sent.append((to, body))
        return super().send_text(phone_number_id, to, body)

    def send_document(
        self, phone_number_id: str, to: str, file_path: Path, filename: str, caption: str | None
    ) -> str:
        self.documents.append((to, filename, caption))
        return super().send_document(phone_number_id, to, file_path, filename, caption)


REGISTRY_YAML = """
doctor_name: Dr. Test
prescriptions_dir: ./prescriptions
require_name_in_lab_result: true
prescriptions:
  - {id: RX-2026-0001, patient_name: Jean Dupont, patient_phone: "+33 6 12 34 56 78",
     file: rx-jean-dupont.pdf, approved: true}
  - {id: RX-2026-0002, patient_name: Marie Martin, patient_phone: "+33 6 98 76 54 32",
     file: rx-marie-martin.pdf, approved: true}
"""


@pytest.fixture
def registry_file(tmp_path: Path) -> Path:
    """A private copy of the registry and prescriptions that tests may edit."""
    shutil.copytree(ROOT / "samples" / "prescriptions", tmp_path / "prescriptions")
    path = tmp_path / "prescriptions.yaml"
    path.write_text(REGISTRY_YAML, encoding="utf-8")
    return path


@pytest.fixture
def settings(tmp_path: Path, registry_file: Path) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=f"sqlite:///{(tmp_path / 'test.db').as_posix()}",
        whatsapp_app_secret=APP_SECRET,  # type: ignore[arg-type]
        whatsapp_verify_token="verify-me",  # type: ignore[arg-type]
        piolet_phone_number_id=PIOLET_NUMBER_ID,
        piolet_catalogue_file=ROOT / "config" / "piolet_catalogue.yaml",
        doctor_phone_number_id=DOCTOR_NUMBER_ID,
        prescriptions_file=registry_file,
        lab_results_dir=tmp_path / "lab_results",
        console_media_dir=tmp_path / "media",
        log_level="WARNING",
        recovery_interval_seconds=0,
    )


@pytest.fixture
def media(settings: Settings) -> Callable[[Path, str], str]:
    """Put a file where the console transport "downloads" media from."""

    def put(source: Path, media_id: str) -> str:
        settings.console_media_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, settings.console_media_dir / media_id)
        return media_id

    return put


@pytest.fixture
def db(settings: Settings) -> Database:
    database = Database(settings.database_url)
    database.create_all()
    return database


@pytest.fixture
def whatsapp(settings: Settings) -> RecordingWhatsApp:
    return RecordingWhatsApp(settings.console_media_dir)


@pytest.fixture
def make_client(
    settings: Settings, db: Database, whatsapp: RecordingWhatsApp
) -> Iterator[Callable[[ScriptedChatModel], tuple[TestClient, Container]]]:
    clients: list[TestClient] = []

    def factory(model: ScriptedChatModel) -> tuple[TestClient, Container]:
        container = build_container(settings, db=db, whatsapp=whatsapp, chat_model=model)
        client = TestClient(create_app(settings, container))
        clients.append(client)
        return client, container

    yield factory
    for client in clients:
        client.close()


def text_payload(
    body: str, wamid: str, sender: str = CUSTOMER, phone_number_id: str = PIOLET_NUMBER_ID
) -> dict[str, Any]:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "waba",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": "15550000000",
                                "phone_number_id": phone_number_id,
                            },
                            "contacts": [{"wa_id": sender, "profile": {"name": "Site Manager"}}],
                            "messages": [
                                {
                                    "from": sender,
                                    "id": wamid,
                                    "timestamp": "1766400000",
                                    "type": "text",
                                    "text": {"body": body},
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


def post_signed(client: TestClient, payload: dict[str, Any], secret: str = APP_SECRET) -> Any:
    raw = json.dumps(payload).encode()
    return client.post(
        "/webhook",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": compute_signature(secret, raw),
        },
    )


def document_payload(
    media_id: str,
    wamid: str,
    sender: str,
    filename: str = "results.pdf",
    mime_type: str = "application/pdf",
    phone_number_id: str = DOCTOR_NUMBER_ID,
) -> dict[str, Any]:
    payload = text_payload("", wamid, sender=sender, phone_number_id=phone_number_id)
    message = payload["entry"][0]["changes"][0]["value"]["messages"][0]
    del message["text"]
    message["type"] = "document"
    message["document"] = {"id": media_id, "mime_type": mime_type, "filename": filename}
    return payload
