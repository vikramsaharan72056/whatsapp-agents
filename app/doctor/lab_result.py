"""Reading a lab result PDF: storing it and checking whose it is."""

from __future__ import annotations

import hashlib
import io
import logging
import re
import unicodedata
from enum import StrEnum
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import PyPdfError

from app.doctor.registry import PDF_MAGIC

logger = logging.getLogger(__name__)

MAX_PAGES_READ = 20


def stored_path(lab_results_dir: Path, wamid: str) -> Path:
    """Where a lab result is kept. Derived from the WhatsApp message ID, so a
    retry finds the file saved by the first attempt; hashed so no patient data
    ends up in a file name."""
    digest = hashlib.sha256(wamid.encode()).hexdigest()[:24]
    return lab_results_dir / f"lab-{digest}.pdf"


def is_pdf(data: bytes) -> bool:
    return data.startswith(PDF_MAGIC)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def extract_text(data: bytes) -> str:
    """Text of the first pages, or "" for a scan or a damaged file."""
    try:
        reader = PdfReader(io.BytesIO(data))
        pages = reader.pages[:MAX_PAGES_READ]
        return "\n".join(page.extract_text() or "" for page in pages)
    except (PyPdfError, ValueError, KeyError, OSError):
        logger.warning("lab result text extraction failed")
        return ""


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    plain = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(re.sub(r"[^a-z0-9]+", " ", plain).split())


class NameCheck(StrEnum):
    MATCH = "match"
    MISMATCH = "mismatch"
    UNREADABLE = "unreadable"


def check_patient_name(lab_text: str, patient_name: str) -> NameCheck:
    """Every part of the patient's name must appear as a whole word in the lab
    result ("Jean Dupont" matches "Patient: DUPONT Jean", accents ignored).
    """
    folded = _fold(lab_text)
    if len(folded) < 20:
        return NameCheck.UNREADABLE
    words = set(folded.split())
    parts = [part for part in _fold(patient_name).split() if len(part) >= 2]
    if parts and all(part in words for part in parts):
        return NameCheck.MATCH
    return NameCheck.MISMATCH
