"""add group invite support

Revision ID: 9f4d1b6e7a2c
Revises: 84cedd7484ba
Create Date: 2026-04-30 00:00:00.000000

"""
from typing import Sequence, Union
import uuid
import re

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "9f4d1b6e7a2c"
down_revision: Union[str, Sequence[str], None] = "84cedd7484ba"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _lead_value(lead_data, *keys):
    if not isinstance(lead_data, dict):
        return None
    normalized = {str(k).strip().lower(): v for k, v in lead_data.items()}
    for key in keys:
        candidate = normalized.get(str(key).strip().lower())
        if candidate is not None:
            return candidate
    return None


def _to_str(value):
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _to_bool(value):
    text = (_to_str(value) or "").lower()
    return text in {"yes", "true", "1", "y", "requested", "on"}


def _to_int(value):
    text = _to_str(value)
    if not text:
        return None
    digits = re.sub(r"\D", "", text)
    if not digits:
        return None
    return min(int(digits[:8]), 99999999)


def _to_group_code(value):
    text = (_to_str(value) or "").lower()
    return text in {"yes", "true", "1", "y", "group", "group / promo code", "group promo code", "group_promo_code"}


def upgrade() -> None:
    op.add_column("invite_code", sa.Column("host_name", sa.String(), nullable=True))
    op.add_column("invite_code", sa.Column("email_request", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("invite_code", sa.Column("follower_count", sa.Integer(), nullable=True))
    op.add_column("invite_code", sa.Column("social_url", sa.String(), nullable=True))
    op.add_column("invite_code", sa.Column("is_group_code", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_check_constraint(
        "ck_invite_code_follower_count_8_digits",
        "invite_code",
        "follower_count IS NULL OR (follower_count >= 0 AND follower_count <= 99999999)",
    )
    op.create_index("ix_invite_code_is_group_code", "invite_code", ["is_group_code"], unique=False)

    op.create_table(
        "invite_code_redemption",
        sa.Column("invite_code_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["invite_code_id"], ["invite_code.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("invite_code_id", "user_id", name="uq_invite_code_redemption_code_user"),
    )
    op.create_index("ix_invite_code_redemption_invite_code_id", "invite_code_redemption", ["invite_code_id"], unique=False)
    op.create_index("ix_invite_code_redemption_user_id", "invite_code_redemption", ["user_id"], unique=False)

    connection = op.get_bind()
    legacy_rows = connection.execute(
        sa.text(
            """
            SELECT id, used_by_id, COALESCE(used_at, created_at) AS redeemed_at, COALESCE(used_at, updated_at) AS updated_at
            FROM invite_code
            WHERE used_by_id IS NOT NULL
            """
        )
    ).mappings()
    for row in legacy_rows:
        connection.execute(
            sa.text(
                """
                INSERT INTO invite_code_redemption (id, invite_code_id, user_id, created_at, updated_at)
                VALUES (:id, :invite_code_id, :user_id, :created_at, :updated_at)
                """
            ),
            {
                "id": uuid.uuid4(),
                "invite_code_id": row["id"],
                "user_id": row["used_by_id"],
                "created_at": row["redeemed_at"],
                "updated_at": row["updated_at"],
            },
        )

    metadata_rows = connection.execute(
        sa.text(
            """
            SELECT id, lead_data
            FROM invite_code
            """
        )
    ).mappings()
    for row in metadata_rows:
        lead_data = row["lead_data"] or {}
        host_name = _to_str(_lead_value(lead_data, "Host Name", "Host"))
        email_request = _to_bool(_lead_value(lead_data, "Email Request", "Email Requested", "Requested Access"))
        follower_count = _to_int(_lead_value(lead_data, "Followers", "Follower", "# of Followers", "Follower Count", "Number of Followers"))
        social_url = _to_str(
            _lead_value(
                lead_data,
                "LinkedIn / Facebook URL",
                "LinkedIn/Facebook URL",
                "LinkedIn URL",
                "Facebook URL",
                "Social URL",
                "linkedin ID",
                "linkedin ID / URL",
            )
        )
        is_group_code = _to_group_code(_lead_value(lead_data, "Invite Type", "Group / Promo Code", "Group Promo Code"))

        connection.execute(
            sa.text(
                """
                UPDATE invite_code
                SET host_name = COALESCE(:host_name, host_name),
                    email_request = CASE
                        WHEN :email_request IS TRUE THEN TRUE
                        ELSE email_request
                    END,
                    follower_count = COALESCE(:follower_count, follower_count),
                    social_url = COALESCE(:social_url, social_url),
                    is_group_code = CASE
                        WHEN :is_group_code IS TRUE THEN TRUE
                        ELSE is_group_code
                    END
                WHERE id = :invite_id
                """
            ),
            {
                "invite_id": row["id"],
                "host_name": host_name,
                "email_request": email_request,
                "follower_count": follower_count,
                "social_url": social_url,
                "is_group_code": is_group_code,
            },
        )

    op.alter_column("invite_code", "email_request", server_default=None)
    op.alter_column("invite_code", "is_group_code", server_default=None)


def downgrade() -> None:
    op.drop_index("ix_invite_code_redemption_user_id", table_name="invite_code_redemption")
    op.drop_index("ix_invite_code_redemption_invite_code_id", table_name="invite_code_redemption")
    op.drop_table("invite_code_redemption")

    op.drop_index("ix_invite_code_is_group_code", table_name="invite_code")
    op.drop_constraint("ck_invite_code_follower_count_8_digits", "invite_code", type_="check")
    op.drop_column("invite_code", "is_group_code")
    op.drop_column("invite_code", "social_url")
    op.drop_column("invite_code", "follower_count")
    op.drop_column("invite_code", "email_request")
    op.drop_column("invite_code", "host_name")
