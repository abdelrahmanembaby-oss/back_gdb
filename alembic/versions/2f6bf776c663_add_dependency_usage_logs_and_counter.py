"""add dependency usage logs and counter

Revision ID: 2f6bf776c663
Revises: 2849270cefaa
Create Date: 2026-03-16 16:56:21.721714

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = '2f6bf776c663'
down_revision: Union[str, Sequence[str], None] = '2849270cefaa'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "dependency_registry",
        sa.Column("usage_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "dependency_registry",
        sa.Column("rejection_reason", sa.String(), nullable=True),
    )

    op.create_table(
        "dependency_usage_log",
        sa.Column("dependency_id", sa.Integer(), nullable=False),
        sa.Column("dependency_name_snapshot", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("purpose", sa.Text(), nullable=True),
        sa.Column("prompt_excerpt", sa.Text(), nullable=True),
        sa.Column("version_hint", sa.String(), nullable=True),
        sa.Column("blocked_reason", sa.String(), nullable=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["dependency_id"], ["dependency_registry.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["session_id"], ["session.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_index(op.f("ix_dependency_usage_log_dependency_id"), "dependency_usage_log", ["dependency_id"], unique=False)
    op.create_index(op.f("ix_dependency_usage_log_dependency_name_snapshot"), "dependency_usage_log", ["dependency_name_snapshot"], unique=False)
    op.create_index(op.f("ix_dependency_usage_log_action"), "dependency_usage_log", ["action"], unique=False)
    op.create_index(op.f("ix_dependency_usage_log_user_id"), "dependency_usage_log", ["user_id"], unique=False)
    op.create_index(op.f("ix_dependency_usage_log_session_id"), "dependency_usage_log", ["session_id"], unique=False)

    # Existing server default can remain, but remove it after migration so application owns writes.
    op.alter_column("dependency_registry", "usage_count", server_default=None)


def downgrade() -> None:
    op.drop_index(op.f("ix_dependency_usage_log_session_id"), table_name="dependency_usage_log")
    op.drop_index(op.f("ix_dependency_usage_log_user_id"), table_name="dependency_usage_log")
    op.drop_index(op.f("ix_dependency_usage_log_action"), table_name="dependency_usage_log")
    op.drop_index(op.f("ix_dependency_usage_log_dependency_name_snapshot"), table_name="dependency_usage_log")
    op.drop_index(op.f("ix_dependency_usage_log_dependency_id"), table_name="dependency_usage_log")
    op.drop_table("dependency_usage_log")

    op.drop_column("dependency_registry", "rejection_reason")
    op.drop_column("dependency_registry", "usage_count")
