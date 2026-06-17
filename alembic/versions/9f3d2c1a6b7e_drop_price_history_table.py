"""drop price_history table

Revision ID: 9f3d2c1a6b7e
Revises: b0c51525f50a
Create Date: 2026-03-18 12:05:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "9f3d2c1a6b7e"
down_revision: Union[str, Sequence[str], None] = "b0c51525f50a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_index("idx_price_active", table_name="price_history")
    op.drop_index(op.f("ix_price_history_start_at"), table_name="price_history")
    op.drop_index(op.f("ix_price_history_resource_type"), table_name="price_history")
    op.drop_index(op.f("ix_price_history_end_at"), table_name="price_history")
    op.drop_table("price_history")


def downgrade() -> None:
    """Downgrade schema."""
    op.create_table(
        "price_history",
        sa.Column("resource_type", sa.String(), nullable=False),
        sa.Column("price", sa.Numeric(precision=18, scale=8), nullable=False),
        sa.Column("start_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("idx_price_active", "price_history", ["resource_type", "end_at"], unique=False)
    op.create_index(op.f("ix_price_history_end_at"), "price_history", ["end_at"], unique=False)
    op.create_index(op.f("ix_price_history_resource_type"), "price_history", ["resource_type"], unique=False)
    op.create_index(op.f("ix_price_history_start_at"), "price_history", ["start_at"], unique=False)
