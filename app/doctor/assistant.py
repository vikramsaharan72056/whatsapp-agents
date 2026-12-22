"""Doctor route: a patient sends a lab result, gets their approved prescription.

Decision, in order. Anything short of a clear match is held for the practice
and the patient gets the same neutral acknowledgement, which says nothing
about other patients or about why:

1. Only PDF documents are lab results.
2. Who sent it: the WhatsApp sender number (verified by WhatsApp).
3. Which prescription: an *approved* registry entry for that exact number.
4. Is it really theirs: the patient's name must appear in the lab result.
   With several approved prescriptions on one number (a family sharing a
   phone), the name picks the one; if it cannot, nothing is sent.
5. Not twice: a prescription already delivered is never sent again
   (unique ``prescription_delivery.prescription_id`` + unique outbound key).
   "Already sent" is said only when WhatsApp accepted it; a failed send is
   sent when the patient asks again, and an unknown outcome is held.

No LLM is involved: every step here has a right answer, and a wrong one sends
medical data to the wrong person.
"""

from __future__ import annotations

import logging
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.common.errors import IntegrationError
from app.common.logging import log_event
from app.db import as_utc
from app.doctor import lab_result
from app.doctor.lab_result import NameCheck
from app.doctor.models import LabResult, LabResultStatus, PrescriptionDelivery
from app.doctor.registry import Prescription, Registry, load_registry
from app.inbox.handler import Reply
from app.inbox.models import InboundMessage, OutboundMessage, OutboundStatus
from app.whatsapp.client import WhatsAppClient

logger = logging.getLogger(__name__)

ASK_FOR_PDF = (
    "Hello! Please send your lab results as a PDF document. Once they are "
    "received, your prescription will be sent to you here."
)
COULD_NOT_OPEN = "Sorry, we couldn't open your file. Please send your lab results again as a PDF."
RECEIVED_FOR_REVIEW = (
    "Thank you, we have received your lab results. The practice will review "
    "them and get back to you."
)
ERROR_MESSAGE = (
    "Thank you for your message. We couldn't process it automatically; "
    "the practice will get back to you."
)


def prescription_caption(doctor_name: str) -> str:
    return (
        f"Thank you, we have received your lab results. Here is your prescription "
        f"from {doctor_name}."
    )


def already_sent_message(sent_on: str) -> str:
    return (
        f"Thank you, we have received your lab results. Your prescription was already "
        f"sent to you in this conversation on {sent_on}."
    )


def delivery_key(prescription_id: str) -> str:
    return f"prescription:{prescription_id}"


class DoctorAssistant:
    def __init__(
        self,
        whatsapp: WhatsAppClient,
        prescriptions_file: Path,
        lab_results_dir: Path,
        max_bytes: int,
    ) -> None:
        self._whatsapp = whatsapp
        self._prescriptions_file = prescriptions_file
        self._lab_results_dir = lab_results_dir
        self._max_bytes = max_bytes

    def prepare(self, inbound: InboundMessage) -> None:
        """Download and store the PDF (no database writes here)."""
        if not self._is_pdf_message(inbound) or not inbound.media_id:
            return
        target = lab_result.stored_path(self._lab_results_dir, inbound.wamid)
        if target.is_file():
            return  # saved by an earlier attempt
        try:
            data = self._whatsapp.download_media(inbound.media_id)
        except IntegrationError as exc:
            inbound.error_type = f"download:{type(exc).__name__}"
            log_event(
                logger,
                logging.WARNING,
                "doctor.download_failed",
                wamid=inbound.wamid,
                error_type=type(exc).__name__,
            )
            return
        if len(data) > self._max_bytes or not lab_result.is_pdf(data):
            inbound.error_type = "download:not_a_valid_pdf"
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def handle(self, session: Session, inbound: InboundMessage) -> list[Reply]:
        phone = inbound.from_phone
        if not self._is_pdf_message(inbound):
            if inbound.message_type == "document":
                self._record(session, inbound, LabResultStatus.NOT_A_PDF, None, None)
            return [Reply(body=ASK_FOR_PDF)]

        path = lab_result.stored_path(self._lab_results_dir, inbound.wamid)
        if not path.is_file():
            self._record(session, inbound, LabResultStatus.NOT_A_PDF, None, None)
            return [Reply(body=COULD_NOT_OPEN)]
        data = path.read_bytes()

        registry = load_registry(self._prescriptions_file)
        status, prescription = self._match(registry, phone, lab_result.extract_text(data))
        if prescription is None:
            self._record(session, inbound, status, path, data)
            log_event(
                logger,
                logging.INFO,
                "doctor.held_for_review",
                phone=phone,
                status=status,
                inbound_id=inbound.id,
            )
            return [Reply(body=RECEIVED_FOR_REVIEW)]

        key = delivery_key(prescription.id)
        existing = session.scalars(
            select(PrescriptionDelivery).where(
                PrescriptionDelivery.prescription_id == prescription.id
            )
        ).first()
        if existing is not None:
            # "Already sent" only when WhatsApp accepted it. A send that failed
            # (or never ran) is retried by returning the same keyed reply: the
            # inbox re-queues the existing row, so it is still sent once.
            outbound = session.scalars(
                select(OutboundMessage).where(
                    OutboundMessage.idempotency_key == existing.outbound_key
                )
            ).first()
            sent = outbound is not None and outbound.status == OutboundStatus.SENT
            if sent and outbound is not None:
                self._record(
                    session, inbound, LabResultStatus.ALREADY_SENT, path, data, prescription.id
                )
                log_event(
                    logger,
                    logging.INFO,
                    "doctor.already_sent",
                    phone=phone,
                    prescription_id=prescription.id,
                    delivery_id=existing.id,
                )
                sent_at = as_utc(outbound.sent_at or existing.created_at)
                return [Reply(body=already_sent_message(sent_at.strftime("%d/%m/%Y")))]
            if outbound is not None and outbound.status in (
                OutboundStatus.SENDING,
                OutboundStatus.UNKNOWN,
            ):
                # WhatsApp may have it: sending again could duplicate a
                # prescription, saying "already sent" could be false.
                self._record(
                    session, inbound, LabResultStatus.DELIVERY_UNKNOWN, path, data, prescription.id
                )
                log_event(
                    logger,
                    logging.WARNING,
                    "doctor.delivery_unknown",
                    phone=phone,
                    prescription_id=prescription.id,
                    status=outbound.status,
                )
                return [Reply(body=RECEIVED_FOR_REVIEW)]
            self._record(
                session, inbound, LabResultStatus.SENT_PRESCRIPTION, path, data, prescription.id
            )
            log_event(
                logger,
                logging.INFO,
                "doctor.prescription_resend",
                phone=phone,
                prescription_id=prescription.id,
                status=outbound.status if outbound else None,
            )
            return [self._prescription_reply(registry, prescription, key)]

        result = self._record(
            session, inbound, LabResultStatus.SENT_PRESCRIPTION, path, data, prescription.id
        )
        session.add(
            PrescriptionDelivery(
                prescription_id=prescription.id,
                patient_phone=phone,
                file_sha256=lab_result.sha256(prescription.path.read_bytes()),
                lab_result_id=result.id,
                outbound_key=key,
            )
        )
        session.flush()  # the unique prescription_id is enforced here, before anything is sent
        log_event(
            logger,
            logging.INFO,
            "doctor.prescription_queued",
            phone=phone,
            prescription_id=prescription.id,
        )
        return [self._prescription_reply(registry, prescription, key)]

    # ------------------------------------------------------------------------------------

    @staticmethod
    def _prescription_reply(registry: Registry, prescription: Prescription, key: str) -> Reply:
        return Reply(
            body=prescription_caption(registry.doctor_name),
            document=prescription.path,
            filename=prescription.path.name,
            dedupe_key=key,
        )

    @staticmethod
    def _is_pdf_message(inbound: InboundMessage) -> bool:
        mime = (inbound.media_mime_type or "").lower()
        name = (inbound.media_filename or "").lower()
        return inbound.message_type == "document" and (
            mime == "application/pdf" or name.endswith(".pdf")
        )

    @staticmethod
    def _match(
        registry: Registry, phone: str, lab_text: str
    ) -> tuple[LabResultStatus, Prescription | None]:
        candidates = registry.approved_for(phone)
        if not candidates:
            return LabResultStatus.NO_PRESCRIPTION, None

        checks = {p.id: lab_result.check_patient_name(lab_text, p.patient_name) for p in candidates}
        matching = [p for p in candidates if checks[p.id] is NameCheck.MATCH]
        if len(matching) == 1:
            return LabResultStatus.SENT_PRESCRIPTION, matching[0]
        if len(matching) > 1:
            return LabResultStatus.AMBIGUOUS, None

        unreadable = all(check is NameCheck.UNREADABLE for check in checks.values())
        if unreadable:
            if len(candidates) == 1 and not registry.require_name_in_lab_result:
                return LabResultStatus.SENT_PRESCRIPTION, candidates[0]
            return LabResultStatus.UNREADABLE, None
        return (
            LabResultStatus.NAME_MISMATCH if len(candidates) == 1 else LabResultStatus.AMBIGUOUS
        ), None

    @staticmethod
    def _record(
        session: Session,
        inbound: InboundMessage,
        status: LabResultStatus,
        path: Path | None,
        data: bytes | None,
        prescription_id: str | None = None,
    ) -> LabResult:
        row = LabResult(
            inbound_id=inbound.id,
            patient_phone=inbound.from_phone,
            file_path=str(path) if path else None,
            sha256=lab_result.sha256(data) if data else None,
            size_bytes=len(data) if data else None,
            status=status,
            prescription_id=prescription_id,
        )
        session.add(row)
        session.flush()
        return row
