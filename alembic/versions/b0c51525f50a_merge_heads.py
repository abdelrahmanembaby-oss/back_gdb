"""merge heads

Revision ID: b0c51525f50a
Revises: 2849270cefaa, 7f3c8a2f1b2e
Create Date: 2026-03-17 12:33:55.186100

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b0c51525f50a'
down_revision: Union[str, Sequence[str], None] = ('2849270cefaa', '7f3c8a2f1b2e')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
