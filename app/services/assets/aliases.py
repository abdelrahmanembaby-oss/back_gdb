from __future__ import annotations

import base64
import hashlib
import re
from collections import defaultdict
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select

from app.models.files import Asset
from app.services.database import database_service
from app.utils.general import run_async

ALIAS_PATTERN = re.compile(r"^a[a-z2-7]{6,26}$", re.IGNORECASE)
MIN_ALIAS_CODE_LEN = 6
MAX_ALIAS_CODE_LEN = 26


def _build_asset_alias_code(session_id: str, asset_id: str) -> str:
    seed = f"{session_id}:{asset_id}".encode("utf-8")
    digest = hashlib.blake2b(seed, digest_size=16).digest()
    code = base64.b32encode(digest).decode("ascii").rstrip("=")
    return code


def _assign_unique_aliases(session_id: str, asset_ids: list[str]) -> dict[str, str]:
    codes = {asset_id: _build_asset_alias_code(session_id, asset_id) for asset_id in asset_ids}
    lengths = {asset_id: MIN_ALIAS_CODE_LEN for asset_id in asset_ids}

    while True:
        groups: dict[str, list[str]] = defaultdict(list)
        for asset_id in asset_ids:
            groups[codes[asset_id][:lengths[asset_id]]].append(asset_id)

        collisions = [group for group in groups.values() if len(group) > 1]
        if not collisions:
            break

        progressed = False
        for group in collisions:
            for asset_id in group:
                if lengths[asset_id] < min(MAX_ALIAS_CODE_LEN, len(codes[asset_id])):
                    lengths[asset_id] += 1
                    progressed = True

        if not progressed:
            raise ValueError("Unable to assign unique asset aliases for session")

    return {asset_id: f"A{codes[asset_id][:lengths[asset_id]]}" for asset_id in asset_ids}


def normalize_asset_alias(value: str | None) -> str | None:
    if not value:
        return None
    alias = str(value).strip().upper()
    if not ALIAS_PATTERN.fullmatch(alias):
        return None
    return alias


async def list_session_asset_alias_rows(session_id: str) -> list[dict[str, Any]]:
    async with database_service.get_session_maker() as session:
        result = await session.execute(
            select(
                Asset.id,
                Asset.name,
            )
            .where(
                Asset.session_id == UUID(str(session_id)),
                Asset.deleted_at.is_(None),
            )
            .order_by(Asset.id.asc())
        )
        rows = result.all()

    asset_ids = [str(row.id) for row in rows]
    alias_by_asset_id = _assign_unique_aliases(session_id, asset_ids)
    aliased: list[dict[str, Any]] = []
    for row in rows:
        aliased.append(
            {
                "alias": alias_by_asset_id[str(row.id)],
                "asset_id": str(row.id),
                "name": row.name,
            }
        )
    return aliased


async def resolve_session_asset_alias(session_id: str, handle: str | None) -> Optional[str]:
    alias = normalize_asset_alias(handle)
    if not alias or not session_id:
        return None

    for row in await list_session_asset_alias_rows(session_id):
        if row["alias"] == alias:
            return row["asset_id"]
    return None


def resolve_session_asset_alias_sync(session_id: str, handle: str | None) -> Optional[str]:
    if not session_id:
        return None
    return run_async(resolve_session_asset_alias(session_id, handle))


def resolve_session_asset_handle_sync(session_id: str, handle: str | None) -> Optional[str]:
    """Resolve a session-local asset handle to its canonical asset UUID.

    Returns the original handle when it is not a session alias.
    """
    resolved = resolve_session_asset_alias_sync(session_id, handle)
    return resolved or handle
