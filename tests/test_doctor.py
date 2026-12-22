"""Exercise 2 through the real webhook, inbox, registry and PDF checks."""

import shutil
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.doctor.models import LabResult, LabResultStatus, PrescriptionDelivery
from app.doctor.registry import normalize_phone
from scripts.make_sample_pdfs import write_pdf
from tests.conftest import (
    DOCTOR_NUMBER_ID,
    JEAN,
    MARIE,
    ROOT,
    ScriptedChatModel,
    document_payload,
    post_signed,
    text_payload,
)

LAB_JEAN = ROOT / "samples" / "lab_results" / "lab-jean-dupont.pdf"
LAB_MARIE = ROOT / "samples" / "lab_results" / "lab-marie-martin.pdf"


@pytest.fixture
def client(make_client):
    test_client, _ = make_client(ScriptedChatModel({}))
    return test_client


@pytest.fixture
def media(settings):
    """Put a file where the console transport "downloads" media from."""

    def put(source: Path, media_id: str) -> str:
        settings.console_media_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, settings.console_media_dir / media_id)
        return media_id

    return put


def statuses(db) -> list[str]:
    with db.session() as s:
        return list(s.scalars(select(LabResult.status).order_by(LabResult.id)))


def test_patient_receives_their_approved_prescription(client, media, whatsapp, db) -> None:
    post_signed(client, document_payload(media(LAB_JEAN, "m1"), "wamid.d1", sender=JEAN))

    assert whatsapp.documents == [
        (
            JEAN,
            "rx-jean-dupont.pdf",
            "Thank you, we have received your lab results. Here is your prescription "
            "from Dr. Test.",
        )
    ]
    assert statuses(db) == [LabResultStatus.SENT_PRESCRIPTION]
    stored = Path(db_value(db, LabResult.file_path))
    assert stored.read_bytes() == LAB_JEAN.read_bytes()  # the lab result is kept


def test_each_prescription_is_sent_once(client, media, whatsapp, db) -> None:
    payload = document_payload(media(LAB_JEAN, "m1"), "wamid.d1", sender=JEAN)
    for _ in range(3):  # redelivered webhook
        post_signed(client, payload)
    # The patient sends the result again, as a new message.
    post_signed(client, document_payload(media(LAB_JEAN, "m2"), "wamid.d2", sender=JEAN))

    assert len(whatsapp.documents) == 1
    assert "already sent to you" in whatsapp.sent[-1][1]
    assert statuses(db) == [LabResultStatus.SENT_PRESCRIPTION, LabResultStatus.ALREADY_SENT]
    with db.session() as s:
        assert s.scalar(select(func.count()).select_from(PrescriptionDelivery)) == 1


def test_someone_elses_lab_result_is_held(client, media, whatsapp, db) -> None:
    # Jean's phone sends Marie's results: the name check stops it.
    post_signed(client, document_payload(media(LAB_MARIE, "m1"), "wamid.d1", sender=JEAN))

    assert whatsapp.documents == []
    assert "will review" in whatsapp.sent[-1][1]
    assert statuses(db) == [LabResultStatus.NAME_MISMATCH]


def test_unknown_number_gets_nothing(client, media, whatsapp, db) -> None:
    post_signed(client, document_payload(media(LAB_JEAN, "m1"), "wamid.d1", sender="447700900123"))

    assert whatsapp.documents == []
    reply = whatsapp.sent[-1][1]
    assert "will review" in reply and "Dupont" not in reply  # reveals nothing
    assert statuses(db) == [LabResultStatus.NO_PRESCRIPTION]


def test_unapproved_prescription_is_not_sent(client, media, whatsapp, registry_file) -> None:
    registry_file.write_text(
        registry_file.read_text().replace(
            "file: rx-jean-dupont.pdf, approved: true", "file: rx-jean-dupont.pdf, approved: false"
        )
    )

    post_signed(client, document_payload(media(LAB_JEAN, "m1"), "wamid.d1", sender=JEAN))

    assert whatsapp.documents == []


def test_registry_changes_apply_without_restart(client, media, whatsapp, registry_file) -> None:
    new_number = "447700900123"
    post_signed(client, document_payload(media(LAB_JEAN, "m1"), "wamid.d1", sender=new_number))
    assert whatsapp.documents == []

    # The practice updates Jean's number in the file; the running app picks it up.
    registry_file.write_text(
        registry_file.read_text().replace("+33 6 12 34 56 78", "+44 7700 900123")
    )
    post_signed(client, document_payload(media(LAB_JEAN, "m2"), "wamid.d2", sender=new_number))

    assert [doc[:2] for doc in whatsapp.documents] == [(new_number, "rx-jean-dupont.pdf")]


def test_shared_phone_picks_the_patient_named_in_the_result(
    client, media, whatsapp, registry_file
) -> None:
    registry_file.write_text(
        registry_file.read_text().replace("+33 6 98 76 54 32", "+33 6 12 34 56 78")
    )

    post_signed(client, document_payload(media(LAB_MARIE, "m1"), "wamid.d1", sender=JEAN))

    assert [doc[:2] for doc in whatsapp.documents] == [(JEAN, "rx-marie-martin.pdf")]


def test_scanned_result_is_held_unless_the_practice_allows_it(
    client, media, whatsapp, registry_file, tmp_path
) -> None:
    scan = tmp_path / "scan.pdf"
    write_pdf(scan, [(12, "")])  # a PDF with no text, like a scanned image

    post_signed(client, document_payload(media(scan, "m1"), "wamid.d1", sender=JEAN))
    assert whatsapp.documents == []

    registry_file.write_text(
        registry_file.read_text().replace(
            "require_name_in_lab_result: true", "require_name_in_lab_result: false"
        )
    )
    post_signed(client, document_payload(media(scan, "m2"), "wamid.d2", sender=JEAN))
    assert [doc[:2] for doc in whatsapp.documents] == [(JEAN, "rx-jean-dupont.pdf")]


def test_non_pdf_messages_get_instructions(client, media, whatsapp, db, tmp_path) -> None:
    post_signed(
        client,
        text_payload("Hello doctor", "wamid.t1", sender=JEAN, phone_number_id=DOCTOR_NUMBER_ID),
    )
    image = tmp_path / "photo.jpg"
    image.write_bytes(b"\xff\xd8\xff not a pdf")
    post_signed(
        client,
        document_payload(
            media(image, "m1"),
            "wamid.t2",
            sender=JEAN,
            filename="photo.jpg",
            mime_type="image/jpeg",
        ),
    )

    assert whatsapp.documents == []
    assert all("as a PDF" in body for _, body in whatsapp.sent)


def test_pdf_label_on_a_non_pdf_file_is_refused(client, media, whatsapp, tmp_path) -> None:
    fake = tmp_path / "fake.pdf"
    fake.write_bytes(b"MZ this is not a pdf")
    post_signed(client, document_payload(media(fake, "m1"), "wamid.f1", sender=JEAN))

    assert whatsapp.documents == []
    assert "couldn't open your file" in whatsapp.sent[-1][1]


def test_broken_registry_sends_nothing(client, media, whatsapp, registry_file) -> None:
    registry_file.write_text("prescriptions: [this is: not valid")

    post_signed(client, document_payload(media(LAB_JEAN, "m1"), "wamid.d1", sender=JEAN))

    assert whatsapp.documents == []
    assert "practice will get back to you" in whatsapp.sent[-1][1]


def test_messages_to_the_doctor_number_never_reach_piolet(client, media, whatsapp, db) -> None:
    post_signed(client, document_payload(media(LAB_MARIE, "m1"), "wamid.d1", sender=MARIE))
    assert [doc[:2] for doc in whatsapp.documents] == [(MARIE, "rx-marie-martin.pdf")]


@pytest.mark.parametrize(
    ("raw", "normalized"),
    [
        ("+33 6 12 34 56 78", "33612345678"),
        ("0033612345678", "33612345678"),
        ("+44 (0) 7700-900123", "447700900123"),
    ],
)
def test_phone_normalization(raw: str, normalized: str) -> None:
    assert normalize_phone(raw) == normalized


def db_value(db, column):
    with db.session() as s:
        return s.scalar(select(column).limit(1))
