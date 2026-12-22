"""Reset the demo: delete all conversations, quotes, reservations, lab results
and prescription deliveries, and put stock back to the catalogue file's
figures. Run it before showing the demo.

    uv run python scripts/reset_demo.py            # asks for confirmation
    uv run python scripts/reset_demo.py --yes

Refuses to run when APP_ENV is "production".
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml
from sqlalchemy import delete, update

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import get_settings
from app.db import Database
from app.doctor.models import LabResult, PrescriptionDelivery
from app.inbox.models import InboundMessage, OutboundMessage
from app.piolet.catalogue import seed_catalogue
from app.piolet.models import Product, Quote, QuoteLine, Reservation


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    args = parser.parse_args()

    settings = get_settings()
    if settings.app_env == "production":
        sys.exit("Refusing to reset a production database.")
    if not args.yes and input(f"Reset all demo data in {settings.database_url}? [y/N] ") != "y":
        sys.exit("Cancelled.")

    db = Database(settings.database_url)
    db.create_all()
    catalogue = yaml.safe_load(settings.piolet_catalogue_file.read_text(encoding="utf-8"))
    with db.session() as session:
        for model in (
            Reservation,
            QuoteLine,
            Quote,
            PrescriptionDelivery,
            LabResult,
            OutboundMessage,
            InboundMessage,
        ):
            session.execute(delete(model))
        seed_catalogue(session, settings.piolet_catalogue_file)
        for product in catalogue["products"]:
            session.execute(
                update(Product).where(Product.ref == product["ref"]).values(stock=product["stock"])
            )
    print("Demo data reset: no conversations, stock back to the catalogue figures.")


if __name__ == "__main__":
    main()
