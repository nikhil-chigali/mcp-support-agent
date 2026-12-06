"""one idempotency_keys table

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-06 01:58:14.345548

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """One idempotency_keys table for every write; drop the per-table key columns (#11)."""
    op.create_table(
        "idempotency_keys",
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("method", sa.Text(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("request_hash", sa.Text(), nullable=False),
        sa.Column("status_code", sa.Integer(), nullable=True),
        sa.Column("response_body", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(status_code IS NULL) = (response_body IS NULL)",
            name=op.f("ck_idempotency_keys_response_complete"),
        ),
        sa.PrimaryKeyConstraint("actor", "key", name=op.f("pk_idempotency_keys")),
    )
    op.drop_constraint(op.f("uq_refunds_idempotency_key"), "refunds", type_="unique")
    op.drop_column("refunds", "request_hash")
    op.drop_column("refunds", "idempotency_key")
    op.drop_constraint(op.f("uq_replacements_idempotency_key"), "replacements", type_="unique")
    op.drop_column("replacements", "idempotency_key")


def downgrade() -> None:
    """Put the per-table key columns back.

    Autogenerate adds them NOT NULL straight away, which fails on any table with
    rows. So: add nullable, backfill a unique placeholder from the id, then
    tighten. The original keys are gone; only the shape comes back.
    """
    op.add_column("replacements", sa.Column("idempotency_key", sa.Text(), nullable=True))
    op.execute("UPDATE replacements SET idempotency_key = 'restored-' || id")
    op.alter_column("replacements", "idempotency_key", nullable=False)
    op.create_unique_constraint(
        op.f("uq_replacements_idempotency_key"), "replacements", ["idempotency_key"]
    )

    op.add_column("refunds", sa.Column("idempotency_key", sa.Text(), nullable=True))
    op.add_column("refunds", sa.Column("request_hash", sa.Text(), nullable=True))
    op.execute("UPDATE refunds SET idempotency_key = 'restored-' || id, request_hash = ''")
    op.alter_column("refunds", "idempotency_key", nullable=False)
    op.alter_column("refunds", "request_hash", nullable=False)
    op.create_unique_constraint(op.f("uq_refunds_idempotency_key"), "refunds", ["idempotency_key"])

    op.drop_table("idempotency_keys")
