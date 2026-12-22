"""Lab results received and prescriptions delivered.

``PrescriptionDelivery.prescription_id`` is unique: a prescription is sent
once, whatever happens afterwards (the patient sends a second lab result, the
webhook is redelivered, processing is retried). Whether it actually went
through is the status of its outbound row (``outbound_key``): a failed send
is retried when the patient asks again, never reported as sent.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from sqlalchemy import DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, utcnow


class LabResultStatus(StrEnum):
    SENT_PRESCRIPTION = "sent_prescription"
    ALREADY_SENT = "already_sent"
    NO_PRESCRIPTION = "no_prescription"  # no approved prescription for this number
    NAME_MISMATCH = "name_mismatch"  # the lab result names someone else
    UNREADABLE = "unreadable"  # no text to check the name against
    AMBIGUOUS = "ambiguous"  # several approved prescriptions fit
    # The prescription was sent before but WhatsApp's answer was lost: the
    # patient may or may not have it. Not resent automatically.
    DELIVERY_UNKNOWN = "delivery_unknown"
    NOT_A_PDF = "not_a_pdf"


# Statuses that need someone at the practice to look at the result.
NEEDS_REVIEW = frozenset(
    {
        LabResultStatus.NO_PRESCRIPTION,
        LabResultStatus.NAME_MISMATCH,
        LabResultStatus.UNREADABLE,
        LabResultStatus.AMBIGUOUS,
        LabResultStatus.DELIVERY_UNKNOWN,
    }
)


class LabResult(Base):
    __tablename__ = "doctor_lab_result"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    inbound_id: Mapped[int] = mapped_column(ForeignKey("inbound_message.id"), unique=True)
    patient_phone: Mapped[str] = mapped_column(String(32), index=True)
    file_path: Mapped[str | None] = mapped_column(String(512))
    sha256: Mapped[str | None] = mapped_column(String(64), index=True)
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(32), index=True)
    prescription_id: Mapped[str | None] = mapped_column(String(64))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PrescriptionDelivery(Base):
    __tablename__ = "doctor_prescription_delivery"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    prescription_id: Mapped[str] = mapped_column(String(64), unique=True)
    patient_phone: Mapped[str] = mapped_column(String(32), index=True)
    file_sha256: Mapped[str] = mapped_column(String(64))
    lab_result_id: Mapped[int] = mapped_column(ForeignKey("doctor_lab_result.id"))
    outbound_key: Mapped[str] = mapped_column(String(200), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
