"""delivery state on outbound messages, weak catalogue keywords

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-22 18:00:00

* outbound_message.attempts / last_attempt_at, index on status: the claim
  (pending -> sending), the recovery sweep and retries of failed sends.
* piolet_product.weak_keywords: generic search words that only break ties.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("outbound_message", schema=None) as batch_op:
        batch_op.add_column(sa.Column("attempts", sa.Integer(), server_default="0", nullable=False))
        batch_op.add_column(sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.create_index(batch_op.f("ix_outbound_message_status"), ["status"], unique=False)
    # Rows sent before this revision count as one attempt.
    op.execute("UPDATE outbound_message SET attempts = 1 WHERE status <> 'pending'")

    with op.batch_alter_table("piolet_product", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("weak_keywords", sa.String(length=512), server_default="", nullable=False)
        )


def downgrade() -> None:
    with op.batch_alter_table("piolet_product", schema=None) as batch_op:
        batch_op.drop_column("weak_keywords")

    with op.batch_alter_table("outbound_message", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_outbound_message_status"))
        batch_op.drop_column("last_attempt_at")
        batch_op.drop_column("attempts")
