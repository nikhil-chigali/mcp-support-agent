"""Cases record as_of; every tool call is logged against its case (#52).

Existing cases are deleted first: they were throwaway test cases with no as_of, and as_of is
required (settled Dec 20, #52).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-20 02:32:50.552405

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "tool_calls",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("case_id", sa.String(length=64), nullable=False),
        sa.Column("tool", sa.String(length=64), nullable=False),
        sa.Column("arguments", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column(
            "called_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["case_id"], ["cases.case_id"], name=op.f("fk_tool_calls_case_id_cases")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tool_calls")),
    )
    op.create_index(op.f("ix_tool_calls_case_id"), "tool_calls", ["case_id"], unique=False)
    op.execute("DELETE FROM cases")
    op.add_column("cases", sa.Column("as_of", sa.Date(), nullable=False))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("cases", "as_of")
    op.drop_index(op.f("ix_tool_calls_case_id"), table_name="tool_calls")
    op.drop_table("tool_calls")
