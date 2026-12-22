"""Generate fictitious sample PDFs for exercise 2 (two lab results, two
prescriptions). Replace them with the samples provided with the test.

    uv run python scripts/make_sample_pdfs.py

Writes a minimal, valid single-page PDF with the standard Helvetica font, so
no PDF library is needed.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PATIENTS = [
    {
        "slug": "jean-dupont",
        "last": "DUPONT",
        "first": "Jean",
        "dob": "14/03/1971",
        "results": [
            ("Glucose (fasting)", "1.32 g/L", "0.70 - 1.10"),
            ("HbA1c", "7.4 %", "< 6.0"),
            ("Creatinine", "9.1 mg/L", "7.0 - 12.0"),
        ],
        "rx": [
            "Metformin 500 mg - 1 tablet morning and evening with meals - 3 months",
            "Repeat HbA1c in 3 months",
        ],
    },
    {
        "slug": "marie-martin",
        "last": "MARTIN",
        "first": "Marie",
        "dob": "02/09/1985",
        "results": [
            ("Haemoglobin", "10.9 g/dL", "12.0 - 16.0"),
            ("Ferritin", "8 ng/mL", "15 - 150"),
            ("TSH", "2.1 mIU/L", "0.4 - 4.0"),
        ],
        "rx": [
            "Ferrous sulfate 80 mg - 1 tablet daily before breakfast - 3 months",
            "Repeat blood count and ferritin in 3 months",
        ],
    },
]


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def write_pdf(path: Path, lines: list[tuple[int, str]]) -> None:
    """``lines`` are (font size, text) pairs, laid out top to bottom."""
    y = 790
    ops = ["BT"]
    for size, text in lines:
        ops.append(f"/F1 {size} Tf 1 0 0 1 56 {y} Tm ({_escape(text)}) Tj")
        y -= size + 10
    ops.append("ET")
    stream = "\n".join(ops).encode("latin-1")

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    ).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(out))


def main() -> None:
    notice = "SAMPLE - fictitious patient, for testing only"
    for p in PATIENTS:
        lab = [
            (18, "Laboratoire d'Analyses Medicales - Results"),
            (10, notice),
            (12, ""),
            (12, f"Patient: {p['last']} {p['first']}"),
            (12, f"Date of birth: {p['dob']}"),
            (12, "Sample collected: 15/12/2026"),
            (12, ""),
            (12, "Test                       Result         Reference"),
        ]
        lab += [(12, f"{name:<26} {value:<14} {ref}") for name, value, ref in p["results"]]
        write_pdf(ROOT / "samples" / "lab_results" / f"lab-{p['slug']}.pdf", lab)

        rx = [
            (18, "Dr. Claire Moreau - General Practitioner"),
            (10, notice),
            (12, ""),
            (12, "PRESCRIPTION - 20/12/2026"),
            (12, f"Patient: {p['first']} {p['last']}, born {p['dob']}"),
            (12, ""),
        ]
        rx += [(12, f"- {line}") for line in p["rx"]]
        rx += [(12, ""), (12, "Signed: Dr. C. Moreau")]
        write_pdf(ROOT / "samples" / "prescriptions" / f"rx-{p['slug']}.pdf", rx)
    print("Sample PDFs written to samples/lab_results and samples/prescriptions")


if __name__ == "__main__":
    main()
