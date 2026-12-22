"""Builds the object graph from settings. Tests build it with fakes instead."""

from __future__ import annotations

from dataclasses import dataclass

from app.config import Settings, WhatsAppTransport
from app.db import Database
from app.doctor import assistant as doctor_assistant
from app.doctor.assistant import DoctorAssistant
from app.inbox.handler import RouteHandler
from app.inbox.models import Route
from app.inbox.service import Inbox
from app.llm.client import ChatModel, OpenAICompatibleChatModel
from app.piolet import messages as piolet_messages
from app.piolet.agent import OrderAgent
from app.piolet.assistant import PioletAssistant
from app.piolet.catalogue import seed_catalogue
from app.speech.transcriber import Transcriber, build_transcriber
from app.whatsapp.client import ConsoleWhatsAppClient, MetaWhatsAppClient, WhatsAppClient


@dataclass
class Container:
    settings: Settings
    db: Database
    whatsapp: WhatsAppClient
    inbox: Inbox


def build_whatsapp(settings: Settings) -> WhatsAppClient:
    if settings.whatsapp_transport is WhatsAppTransport.META:
        return MetaWhatsAppClient(
            base_url=settings.whatsapp_api_base_url,
            api_version=settings.whatsapp_api_version,
            access_token=settings.whatsapp_access_token.get_secret_value(),
        )
    return ConsoleWhatsAppClient(settings.console_media_dir)


def build_chat_model(settings: Settings) -> ChatModel:
    return OpenAICompatibleChatModel(
        base_url=settings.llm_base_url,
        model=settings.llm_model,
        api_key=settings.llm_api_key.get_secret_value(),
        timeout_seconds=settings.llm_timeout_seconds,
    )


def build_container(
    settings: Settings,
    *,
    db: Database | None = None,
    whatsapp: WhatsAppClient | None = None,
    chat_model: ChatModel | None = None,
    transcriber: Transcriber | None = None,
) -> Container:
    db = db or Database(settings.database_url)
    if settings.database_url.startswith("sqlite"):
        db.create_all()
    with db.session() as session:
        seed_catalogue(session, settings.piolet_catalogue_file)

    whatsapp = whatsapp or build_whatsapp(settings)
    transcriber = transcriber or build_transcriber(settings.speech_model, settings.speech_device)
    agent = OrderAgent(chat_model or build_chat_model(settings), settings.llm_max_tool_rounds)

    routes: dict[str, Route] = {}
    handlers: dict[Route, RouteHandler] = {}
    if settings.piolet_phone_number_id:
        routes[settings.piolet_phone_number_id] = Route.PIOLET
        handlers[Route.PIOLET] = PioletAssistant(agent, whatsapp, transcriber)
    if settings.doctor_phone_number_id:
        routes[settings.doctor_phone_number_id] = Route.DOCTOR
        handlers[Route.DOCTOR] = DoctorAssistant(
            whatsapp,
            settings.prescriptions_file,
            settings.lab_results_dir,
            settings.max_lab_result_bytes,
        )

    inbox = Inbox(
        db,
        whatsapp,
        routes,
        handlers,
        fallback_reply={
            Route.PIOLET: piolet_messages.ERROR_MESSAGE,
            Route.DOCTOR: doctor_assistant.ERROR_MESSAGE,
        },
    )
    return Container(settings=settings, db=db, whatsapp=whatsapp, inbox=inbox)
