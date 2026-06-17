"""add links to dependency_registry

Revision ID: a1c3e5f7b9d2
Revises: 486b92549b46
Create Date: 2026-03-23 10:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = 'a1c3e5f7b9d2'
down_revision = '486b92549b46'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'dependency_registry',
        sa.Column('links', JSONB, nullable=True),
    )


def downgrade() -> None:
    op.drop_column('dependency_registry', 'links')
