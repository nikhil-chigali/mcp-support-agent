"""ticket escalation columns

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-09 00:07:46.518843

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Keep an escalation's reason, summary and time on the ticket (#13, decided Dec 9)."""
    op.add_column("tickets", sa.Column("escalation_reason", sa.Text(), nullable=True))
    op.add_column("tickets", sa.Column("escalation_summary", sa.Text(), nullable=True))
    op.add_column("tickets", sa.Column("escalated_at", sa.DateTime(timezone=True), nullable=True))
    # Autogenerate doesn't see a CHECK added to an existing table: written by hand.
    op.create_check_constraint(
        op.f("ck_tickets_escalation_complete"),
        "tickets",
        "num_nonnulls(escalation_reason, escalation_summary, escalated_at) IN (0, 3)",
    )


def downgrade() -> None:
    """Drop the escalation columns (and with them, the record of why tickets were escalated)."""
    op.drop_constraint(op.f("ck_tickets_escalation_complete"), "tickets", type_="check")
    op.drop_column("tickets", "escalated_at")
    op.drop_column("tickets", "escalation_summary")
    op.drop_column("tickets", "escalation_reason")
