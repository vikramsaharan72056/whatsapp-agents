"""List the lab results received on the doctor's number, newest first.

    uv run python scripts/lab_results.py             # everything
    uv run python scripts/lab_results.py --review    # only those waiting for the practice

"Review" results were not answered with a prescription: no approved
prescription for the number, the name in the result did not match, the PDF
had no readable text, or several prescriptions fitted. The stored PDF path is
shown so the practice can open it.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import get_settings
from app.db import Database
from app.doctor.models import NEEDS_REVIEW, LabResult


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--review", action="store_true", help="only results needing review")
    args = parser.parse_args()

    db = Database(get_settings().database_url)
    query = select(LabResult).order_by(LabResult.id.desc())
    if args.review:
        query = query.where(LabResult.status.in_([str(s) for s in NEEDS_REVIEW]))
    with db.session() as session:
        rows = list(session.scalars(query))
    if not rows:
        print("No lab results." if not args.review else "Nothing waiting for review.")
        return
    print(f"{'received (UTC)':17} {'from':15} {'status':18} {'prescription':14} file")
    for row in rows:
        flag = " ⚠" if row.status in NEEDS_REVIEW else ""
        print(
            f"{row.received_at:%Y-%m-%d %H:%M} +{row.patient_phone:14} "
            f"{row.status + flag:18} {row.prescription_id or '-':14} {row.file_path or '-'}"
        )


if __name__ == "__main__":
    main()
