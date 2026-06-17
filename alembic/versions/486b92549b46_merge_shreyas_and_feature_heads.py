"""merge shreyas and feature heads

Revision ID: 486b92549b46
Revises: 2f6bf776c663, b49d846ae22f
Create Date: 2026-03-18 19:43:56.773022

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '486b92549b46'
down_revision: Union[str, Sequence[str], None] = ('2f6bf776c663', 'b49d846ae22f')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
