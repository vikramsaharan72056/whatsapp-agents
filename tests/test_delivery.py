"""Delivery guarantees: a reply is sent at most once, a failed send is never
reported as sent, and work abandoned by a dead instance is picked up again."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select

from app.common.errors import DeliveryUnknown, PermanentError, TransientError
from app.db import utcnow
from app.doctor.models import LabResult, LabResultStatus, PrescriptionDelivery
from app.doctor.registry import load_registry
from app.inbox.models import InboundMessage, InboundStatus, OutboundMessage, OutboundStatus
from app.whatsapp.client import MetaWhatsAppClient
from app.whatsapp.payload import parse_incoming_messages
from tests.conftest import (
    JEAN,
    MARIE,
    ROOT,
    ScriptedChatModel,
    document_payload,
    post_signed,
    say,
    text_payload,
)

LAB_JEAN = ROOT / "samples" / "lab_results" / "lab-jean-dupont.pdf"
LAB_MARIE = ROOT / "samples" / "lab_results" / "lab-marie-martin.pdf"
LATER = timedelta(hours=1)


def fail_documents(whatsapp, *errors: Exception) -> None:
    """Make the next document sends raise ``errors``, in order."""
    queue = list(errors)
    original = whatsapp.send_document

    def send_document(*args, **kwargs):
        if queue:
            raise queue.pop(0)
        return original(*args, **kwargs)

    whatsapp.send_document = send_document


def outbound_rows(db) -> list[OutboundMessage]:
    with db.session() as s:
        return list(s.scalars(select(OutboundMessage).order_by(OutboundMessage.id)))


def lab_statuses(db) -> list[str]:
    with db.session() as s:
        return list(s.scalars(select(LabResult.status).order_by(LabResult.id)))


# -- prescriptions: "already sent" only when it was ---------------------------------


def test_failed_prescription_is_sent_when_the_patient_asks_again(
    make_client, whatsapp, media, db
) -> None:
    fail_documents(whatsapp, PermanentError("whatsapp", "HTTP 403 (meta code 131005)"))
    client, _ = make_client(ScriptedChatModel({}))

    post_signed(client, document_payload(media(LAB_JEAN, "m1"), "wamid.d1", sender=JEAN))
    assert whatsapp.documents == []

    post_signed(client, document_payload(media(LAB_JEAN, "m2"), "wamid.d2", sender=JEAN))
    assert [doc[0] for doc in whatsapp.documents] == [JEAN]  # delivered now, once
    assert not any("already sent" in body for _, body in whatsapp.sent)

    with db.session() as s:
        assert s.scalar(select(func.count()).select_from(PrescriptionDelivery)) == 1
    [row] = [r for r in outbound_rows(db) if r.kind == "document"]
    assert (row.status, row.attempts) == (OutboundStatus.SENT, 2)

    # Now it really was sent: a third result gets "already sent".
    post_signed(client, document_payload(media(LAB_JEAN, "m3"), "wamid.d3", sender=JEAN))
    assert len(whatsapp.documents) == 1
    assert "already sent to you" in whatsapp.sent[-1][1]


def test_unknown_delivery_is_held_not_resent(make_client, whatsapp, media, db) -> None:
    fail_documents(whatsapp, DeliveryUnknown("whatsapp", "network error: ReadTimeout"))
    client, _ = make_client(ScriptedChatModel({}))

    post_signed(client, document_payload(media(LAB_JEAN, "m1"), "wamid.d1", sender=JEAN))
    post_signed(client, document_payload(media(LAB_JEAN, "m2"), "wamid.d2", sender=JEAN))

    assert whatsapp.documents == []  # never sent twice on a guess
    assert "will review" in whatsapp.sent[-1][1]
    assert lab_statuses(db)[-1] == LabResultStatus.DELIVERY_UNKNOWN
    [row] = [r for r in outbound_rows(db) if r.kind == "document"]
    assert row.status == OutboundStatus.UNKNOWN


# -- approval pinned to a file --------------------------------------------------------


def pin(registry_file: Path, prescription_id: str, digest: str) -> None:
    text = registry_file.read_text(encoding="utf-8")
    marker = f"{{id: {prescription_id},"
    registry_file.write_text(
        text.replace(marker, f"{{id: {prescription_id}, sha256: {digest},"), encoding="utf-8"
    )


def test_prescription_replaced_after_approval_is_not_sent(
    make_client, whatsapp, media, db, registry_file
) -> None:
    import hashlib

    jean_pdf = registry_file.parent / "prescriptions" / "rx-jean-dupont.pdf"
    marie_pdf = registry_file.parent / "prescriptions" / "rx-marie-martin.pdf"
    pin(registry_file, "RX-2026-0001", hashlib.sha256(jean_pdf.read_bytes()).hexdigest())
    pin(registry_file, "RX-2026-0002", hashlib.sha256(marie_pdf.read_bytes()).hexdigest())
    jean_pdf.write_bytes(marie_pdf.read_bytes())  # swapped after approval

    registry = load_registry(registry_file)
    assert [p.id for p in registry.prescriptions if p.approved] == ["RX-2026-0002"]

    client, _ = make_client(ScriptedChatModel({}))
    post_signed(client, document_payload(media(LAB_JEAN, "m1"), "wamid.d1", sender=JEAN))
    post_signed(client, document_payload(media(LAB_MARIE, "m2"), "wamid.d2", sender=MARIE))
    assert [doc[0] for doc in whatsapp.documents] == [MARIE]  # Marie unaffected
    assert lab_statuses(db) == [
        LabResultStatus.NO_PRESCRIPTION,
        LabResultStatus.SENT_PRESCRIPTION,
    ]


# -- recovery ---------------------------------------------------------------------------


def record_only(container, payload) -> int:
    """The webhook stored the message, then the instance died."""
    [inbound_id] = container.inbox.record(parse_incoming_messages(payload))
    return inbound_id


def test_abandoned_message_is_answered_by_the_recovery_sweep(make_client, whatsapp, db) -> None:
    client, container = make_client(ScriptedChatModel({"hello": [say("Hi! What do you need?")]}))
    inbound_id = record_only(container, text_payload("hello", "wamid.crash"))
    with db.session() as s:
        s.get(InboundMessage, inbound_id).status = InboundStatus.PROCESSING

    post_signed(client, text_payload("hello", "wamid.crash"))  # redelivery: a no-op
    assert whatsapp.sent == []

    assert container.inbox.recover(now=utcnow())["reprocessed"] == 0  # not stale yet
    counts = container.inbox.recover(now=utcnow() + LATER)
    assert counts["reprocessed"] == 1
    assert whatsapp.sent[-1][1] == "Hi! What do you need?"
    with db.session() as s:
        assert s.get(InboundMessage, inbound_id).status == InboundStatus.DONE


def test_recovery_gives_up_with_an_apology_after_repeated_attempts(
    make_client, whatsapp, db
) -> None:
    _, container = make_client(ScriptedChatModel({}))
    inbound_id = record_only(container, text_payload("hello", "wamid.poison"))
    with db.session() as s:
        s.get(InboundMessage, inbound_id).attempts = 3

    assert container.inbox.recover(now=utcnow() + LATER)["gave_up"] == 1
    assert "something went wrong" in whatsapp.sent[-1][1]
    with db.session() as s:
        assert s.get(InboundMessage, inbound_id).status == InboundStatus.FAILED


def test_send_interrupted_mid_flight_is_marked_unknown_not_resent(
    make_client, whatsapp, db
) -> None:
    client, container = make_client(ScriptedChatModel({"hello": [say("Hi!")]}))
    post_signed(client, text_payload("hello", "wamid.1"))
    [row] = outbound_rows(db)
    with db.session() as s:  # as if the instance died between claim and result
        s.get(OutboundMessage, row.id).status = OutboundStatus.SENDING

    assert container.inbox.recover(now=utcnow() + LATER)["unknown"] == 1
    assert len(whatsapp.sent) == 1
    assert outbound_rows(db)[0].status == OutboundStatus.UNKNOWN


def test_transient_send_failures_are_retried_permanent_ones_are_not(
    make_client, whatsapp, db
) -> None:
    client, container = make_client(
        ScriptedChatModel({"a": [say("reply a")], "b": [say("reply b")]})
    )
    original = whatsapp.send_text
    failures = {
        "reply a": TransientError("whatsapp", "HTTP 503"),
        "reply b": PermanentError("whatsapp", "HTTP 400"),
    }

    def send_text(number_id, to, body):
        if body in failures:
            raise failures.pop(body)
        return original(number_id, to, body)

    whatsapp.send_text = send_text
    post_signed(client, text_payload("a", "wamid.a"))
    post_signed(client, text_payload("b", "wamid.b"))
    assert [r.status for r in outbound_rows(db)] == [OutboundStatus.FAILED] * 2

    assert container.inbox.recover(now=utcnow() + LATER)["resent"] == 1
    assert [body for _, body in whatsapp.sent] == ["reply a"]
    assert [r.status for r in outbound_rows(db)] == [OutboundStatus.SENT, OutboundStatus.FAILED]


def test_a_row_is_sent_by_one_worker_only(make_client, whatsapp, db) -> None:
    _, container = make_client(ScriptedChatModel({}))
    with db.session() as s:
        s.add(
            OutboundMessage(
                idempotency_key="k",
                route="piolet",
                business_phone_number_id="x",
                to_phone="33600000000",
                kind="text",
                body="once",
            )
        )
    [row] = outbound_rows(db)
    assert container.inbox._send_one(row.id) is True
    assert container.inbox._send_one(row.id) is True  # already sent: nothing to do
    assert [body for _, body in whatsapp.sent] == ["once"]


# -- the WhatsApp client never resends on an unknown outcome ------------------------


@pytest.fixture
def no_backoff(monkeypatch):
    for method in (MetaWhatsAppClient._send_message, MetaWhatsAppClient._upload_media):
        monkeypatch.setattr(method.retry, "sleep", lambda _: None)  # type: ignore[attr-defined]


def meta_client(handler) -> tuple[MetaWhatsAppClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def transport(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = MetaWhatsAppClient(base_url="https://graph.test", api_version="v1", access_token="t")
    client._http = httpx.Client(transport=httpx.MockTransport(transport))
    return client, seen


def test_send_timeout_is_unknown_and_not_retried(no_backoff) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out", request=request)

    client, seen = meta_client(handler)
    with pytest.raises(DeliveryUnknown):
        client.send_text("123", JEAN, "hello")
    assert len(seen) == 1


def test_send_that_never_connected_is_retried(no_backoff) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if len(seen) < 3:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json={"messages": [{"id": "wamid.out"}]})

    client, seen = meta_client(handler)
    assert client.send_text("123", JEAN, "hello") == "wamid.out"
    assert len(seen) == 3


# -- concurrency fits the connection pool -------------------------------------------


@pytest.mark.parametrize(("connections", "conversations"), [(20, 9), (10, 4), (4, 1), (1, 1)])
def test_concurrency_cap_leaves_room_in_the_pool(connections: int, conversations: int) -> None:
    from app.inbox.service import Inbox

    assert Inbox.max_concurrent_for(connections) == conversations


def test_conversations_beyond_the_cap_wait_instead_of_failing(settings, whatsapp) -> None:
    import threading
    import time

    from app.container import build_container
    from app.db import Database
    from app.llm.client import AssistantTurn

    class SlowModel:
        """An LLM that thinks for a while and records how many turns overlap."""

        def __init__(self) -> None:
            self.running = 0
            self.peak = 0
            self._lock = threading.Lock()

        def chat(self, messages, tools) -> AssistantTurn:
            with self._lock:
                self.running += 1
                self.peak = max(self.peak, self.running)
            time.sleep(0.2)
            with self._lock:
                self.running -= 1
            return AssistantTurn(content="Hi! What do you need?")

    model = SlowModel()
    db = Database(settings.database_url, pool_size=2, max_overflow=2)  # room for 1
    container = build_container(settings, db=db, whatsapp=whatsapp, chat_model=model)
    assert container.inbox.max_concurrent == 1

    senders = [f"3360000000{i}" for i in range(4)]
    ids = [
        container.inbox.record(
            parse_incoming_messages(text_payload("hello", f"wamid.c{i}", sender=sender))
        )[0]
        for i, sender in enumerate(senders)
    ]
    threads = [threading.Thread(target=container.inbox.process, args=(i,)) for i in ids]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert model.peak == 1
    assert sorted(to for to, _ in whatsapp.sent) == senders
    with db.session() as s:
        assert {s.get(InboundMessage, i).status for i in ids} == {InboundStatus.DONE}
