"""one replacement per line

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-18 00:02:55.211078

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """One replacement per order line (R9, #46): the index on order_item_id becomes unique.

    policy.py refuses a second replacement with a readable 409; this is the backstop for any
    writer that skips it. Fails if a line already has two replacements: delete the extra first.
    """
    op.drop_index(op.f("ix_replacements_order_item_id"), table_name="replacements")
    op.create_index(
        op.f("ix_replacements_order_item_id"), "replacements", ["order_item_id"], unique=True
    )


def downgrade() -> None:
    """Back to a plain index."""
    op.drop_index(op.f("ix_replacements_order_item_id"), table_name="replacements")
    op.create_index(
        op.f("ix_replacements_order_item_id"), "replacements", ["order_item_id"], unique=False
    )
