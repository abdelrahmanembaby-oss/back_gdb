"""add_asset_lineage_columns

Revision ID: 7f3c8a2f1b2e
Revises: 48259aac97f5
Create Date: 2026-03-16 20:05:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "7f3c8a2f1b2e"
down_revision: Union[str, Sequence[str], None] = "48259aac97f5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "assets",
        sa.Column(
            "root_asset_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("assets.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "assets",
        sa.Column(
            "parent_asset_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("assets.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "assets",
        sa.Column(
            "container_asset_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("assets.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "assets",
        sa.Column("asset_role", sa.String(), nullable=True),
    )
    op.add_column(
        "assets",
        sa.Column("is_logical", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.create_index(op.f("ix_assets_root_asset_id"), "assets", ["root_asset_id"], unique=False)
    op.create_index(op.f("ix_assets_parent_asset_id"), "assets", ["parent_asset_id"], unique=False)
    op.create_index(op.f("ix_assets_container_asset_id"), "assets", ["container_asset_id"], unique=False)
    op.create_index(op.f("ix_assets_asset_role"), "assets", ["asset_role"], unique=False)
    op.create_index(op.f("ix_assets_is_logical"), "assets", ["is_logical"], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_assets_is_logical"), table_name="assets")
    op.drop_index(op.f("ix_assets_asset_role"), table_name="assets")
    op.drop_index(op.f("ix_assets_container_asset_id"), table_name="assets")
    op.drop_index(op.f("ix_assets_parent_asset_id"), table_name="assets")
    op.drop_index(op.f("ix_assets_root_asset_id"), table_name="assets")
    op.drop_column("assets", "is_logical")
    op.drop_column("assets", "asset_role")
    op.drop_column("assets", "container_asset_id")
    op.drop_column("assets", "parent_asset_id")
    op.drop_column("assets", "root_asset_id")
