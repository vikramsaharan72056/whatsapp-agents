"""The doctor's prescription registry: which patient gets which approved PDF.

The practice edits ``config/prescriptions.yaml`` and drops PDFs into the
folder it names. No code change and no restart: the file is read again for
every incoming message, and validated each time. A registry that does not
validate stops sending altogether rather than sending on a guess.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.common.errors import PermanentError
from app.common.logging import log_event

PDF_MAGIC = b"%PDF-"

logger = logging.getLogger(__name__)


def normalize_phone(value: str) -> str:
    """Digits only, international format without '+' (what WhatsApp sends as
    the sender: "+33 6 12 34 56 78" -> "33612345678"). A national trunk prefix
    written as "(0)" is dropped: "+44 (0)7700 900123" -> "447700900123"."""
    digits = re.sub(r"\D", "", value.replace("(0)", ""))
    return digits[2:] if digits.startswith("00") else digits


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    patient_name: str = Field(min_length=2)
    patient_phone: str
    file: str
    approved: bool = False
    # Optional pin of the exact file the doctor approved (sha256 of the PDF,
    # printed by scripts/prescription_hash.py). If the file is replaced after
    # approval, that prescription is not sent until the doctor approves again.
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")

    @field_validator("patient_phone")
    @classmethod
    def _phone(cls, value: str) -> str:
        phone = normalize_phone(value)
        if not 8 <= len(phone) <= 15:
            raise ValueError("patient_phone must be an international number, e.g. +33612345678")
        return phone


class _RegistryFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doctor_name: str = "your doctor"
    prescriptions_dir: str = "./prescriptions"
    # Second identity check: the patient's name must appear in the lab result.
    # When the PDF has no readable text (a scan), the prescription is held for
    # the doctor instead of sent, unless this is turned off.
    require_name_in_lab_result: bool = True
    prescriptions: list[_Entry] = []


@dataclass(frozen=True)
class Prescription:
    id: str
    patient_name: str
    patient_phone: str
    path: Path
    approved: bool


@dataclass(frozen=True)
class Registry:
    doctor_name: str
    require_name_in_lab_result: bool
    prescriptions: list[Prescription]

    def approved_for(self, phone: str) -> list[Prescription]:
        wanted = normalize_phone(phone)
        return [p for p in self.prescriptions if p.approved and p.patient_phone == wanted]


def load_registry(path: Path) -> Registry:
    """Read and check the registry. Raises ``PermanentError`` naming the
    problem (never a patient's data) when anything is wrong."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        data = _RegistryFile.model_validate(raw)
    except FileNotFoundError as exc:
        raise PermanentError("registry", f"{path} not found") from exc
    except (yaml.YAMLError, ValidationError) as exc:
        raise PermanentError("registry", f"{path} is invalid: {type(exc).__name__}") from exc

    base = (path.parent / data.prescriptions_dir).resolve()
    ids: set[str] = set()
    prescriptions: list[Prescription] = []
    for entry in data.prescriptions:
        if entry.id in ids:
            raise PermanentError("registry", f"duplicate prescription id {entry.id}")
        ids.add(entry.id)
        file_path = (base / entry.file).resolve()
        if base not in file_path.parents:
            raise PermanentError("registry", f"prescription {entry.id}: file outside the folder")
        approved = entry.approved
        if approved:
            _check_pdf(entry.id, file_path)
            if entry.sha256 and entry.sha256.lower() != _file_sha256(file_path):
                # Only this prescription stops: the others are unaffected.
                log_event(
                    logger,
                    logging.WARNING,
                    "doctor.file_changed_after_approval",
                    prescription_id=entry.id,
                )
                approved = False
        prescriptions.append(
            Prescription(entry.id, entry.patient_name, entry.patient_phone, file_path, approved)
        )
    return Registry(data.doctor_name, data.require_name_in_lab_result, prescriptions)


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _check_pdf(prescription_id: str, path: Path) -> None:
    if not path.is_file():
        raise PermanentError("registry", f"prescription {prescription_id}: file missing")
    with path.open("rb") as fh:
        if fh.read(len(PDF_MAGIC)) != PDF_MAGIC:
            raise PermanentError("registry", f"prescription {prescription_id}: not a PDF")
