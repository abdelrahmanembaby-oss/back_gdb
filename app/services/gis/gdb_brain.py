from __future__ import annotations

from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.models.files import Asset
from app.services.assets.aliases import resolve_session_asset_alias


EDITABLE_CAPABILITIES = {"map"}
SYSTEM_ITEM_TYPES = {"system_table", "metadata_table"}


@dataclass(frozen=True)
class ResolvedGdbTarget:
    asset_id: UUID
    name: str
    kind: str
    editable: bool
    reason: str | None
    metadata: dict[str, Any]


def _norm(value: Any) -> str:
    return " ".join(str(value or "").strip().lower().replace("_", " ").split())


def _score(needle: str, candidate: str) -> float:
    n = _norm(needle)
    c = _norm(candidate)
    if not n or not c:
        return 0.0
    if n == c:
        return 1.0
    if n in c or c in n:
        return 0.88
    return SequenceMatcher(None, n, c).ratio()


async def resolve_asset_handle_to_uuid(
    db,
    *,
    session_id: UUID,
    handle: str,
    container_only: bool = False,
) -> UUID:
    value = str(handle or "").strip()
    if not value:
        raise HTTPException(status_code=400, detail="Asset handle is required")

    alias_id = await resolve_session_asset_alias(str(session_id), value)
    if alias_id:
        return UUID(alias_id)

    try:
        return UUID(value)
    except Exception:
        pass

    assets = (
        await db.execute(
            select(Asset).where(
                Asset.session_id == session_id,
                Asset.deleted_at.is_(None),
            )
        )
    ).scalars().all()

    matches: list[tuple[float, Asset]] = []
    compact_value = value.replace("-", "").lower()
    for asset in assets:
        meta = asset.metadata_ or {}
        is_container = asset.asset_role == "container" or bool(meta.get("container_type"))
        if container_only and not is_container:
            continue
        asset_id = str(asset.id)
        compact_id = asset_id.replace("-", "").lower()
        if compact_id.startswith(compact_value.lower()):
            matches.append((0.99, asset))
            continue
        score = max(_score(value, asset.name), _score(value, meta.get("source_layer_name")))
        if score >= 0.75:
            matches.append((score, asset))

    matches.sort(key=lambda item: item[0], reverse=True)
    if not matches:
        raise HTTPException(status_code=404, detail="Asset handle not found")
    if len(matches) > 1 and abs(matches[0][0] - matches[1][0]) < 0.05:
        raise HTTPException(
            status_code=409,
            detail={"code": "ambiguous_asset_handle", "candidates": [asset.name for _, asset in matches[:5]]},
        )
    return matches[0][1].id


def _is_metadata_only(asset: Asset) -> bool:
    meta = asset.metadata_ or {}
    return (
        meta.get("processing_capability") == "metadata_only"
        or meta.get("gdb_item_type") in SYSTEM_ITEM_TYPES
        or str(meta.get("processing_error_code") or "").startswith("filegdb_internal")
    )


def is_editable_gdb_child(asset: Asset) -> tuple[bool, str | None]:
    meta = asset.metadata_ or {}
    if asset.asset_role == "container" or meta.get("container_type"):
        return False, "parent_container"
    if asset.container_asset_id is None:
        return False, "not_container_child"
    if _is_metadata_only(asset):
        return False, "metadata_only"
    if asset.kind != "vector":
        return False, "not_vector"
    if meta.get("processing_capability") not in EDITABLE_CAPABILITIES:
        return False, "not_map_ready"
    if meta.get("gdb_item_type") == "multipatch":
        return False, "unsupported_multipatch"
    return True, None


async def inspect_container_manifest(db, *, session_id: UUID, asset_id: UUID) -> dict[str, Any]:
    asset = await db.scalar(
        select(Asset)
        .where(Asset.id == asset_id, Asset.session_id == session_id, Asset.deleted_at.is_(None))
        .options(selectinload(Asset.files))
    )
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    meta = asset.metadata_ or {}
    if asset.asset_role != "container" and not meta.get("container_type"):
        raise HTTPException(status_code=400, detail="Asset is not a structured container")

    children = (
        await db.execute(
            select(Asset)
            .where(Asset.container_asset_id == asset.id, Asset.session_id == session_id, Asset.deleted_at.is_(None))
            .order_by(Asset.name.asc())
        )
    ).scalars().all()

    child_items = []
    for child in children:
        editable, reason = is_editable_gdb_child(child)
        child_meta = child.metadata_ or {}
        child_items.append(
            {
                "asset_id": str(child.id),
                "name": child.name,
                "kind": child.kind,
                "editable": editable,
                "non_editable_reason": reason,
                "source_layer_name": child_meta.get("source_layer_name"),
                "source_group_path": child_meta.get("source_group_path"),
                "gdb_item_type": child_meta.get("gdb_item_type"),
                "processing_capability": child_meta.get("processing_capability"),
                "geometry_family": child_meta.get("geometry_family"),
                "fields": child_meta.get("fields") or [],
                "filegdb_domains": child_meta.get("filegdb_domains") or [],
                "filegdb_subtypes": child_meta.get("filegdb_subtypes") or [],
                "filegdb_relationships": child_meta.get("filegdb_relationships") or [],
                "has_attachments": bool(child_meta.get("has_attachments")),
                "attachment_count": int(child_meta.get("attachment_count") or 0),
            }
        )

    return {
        "asset_id": str(asset.id),
        "name": asset.name,
        "container_type": meta.get("container_type") or meta.get("file_format"),
        "processing_status": meta.get("container_processing_status"),
        "children": child_items,
        "domains": (meta.get("filegdb_metadata") or {}).get("domains") or [],
        "subtypes": (meta.get("filegdb_metadata") or {}).get("subtypes") or [],
        "relationships": (meta.get("filegdb_metadata") or {}).get("relationships") or [],
        "attachments": (meta.get("filegdb_metadata") or {}).get("attachments") or [],
        "hierarchy_groups": meta.get("container_hierarchy_groups") or [],
    }


async def resolve_gdb_target(
    db,
    *,
    session_id: UUID,
    query: str,
    container_asset_id: UUID | None = None,
    require_editable: bool = False,
) -> ResolvedGdbTarget:
    try:
        direct_id = await resolve_asset_handle_to_uuid(db, session_id=session_id, handle=query)
    except HTTPException:
        direct_id = None
    stmt = select(Asset).where(Asset.session_id == session_id, Asset.deleted_at.is_(None))
    if container_asset_id:
        stmt = stmt.where(Asset.container_asset_id == container_asset_id)
    assets = (await db.execute(stmt)).scalars().all()
    if direct_id:
        direct = next((asset for asset in assets if asset.id == direct_id), None)
        if direct:
            editable, reason = is_editable_gdb_child(direct)
            if require_editable and not editable:
                raise HTTPException(status_code=400, detail=f"Target is not editable: {reason}")
            return ResolvedGdbTarget(
                asset_id=direct.id,
                name=direct.name,
                kind=direct.kind,
                editable=editable,
                reason=reason,
                metadata=direct.metadata_ or {},
            )
    candidates: list[tuple[float, Asset]] = []
    for asset in assets:
        meta = asset.metadata_ or {}
        if asset.asset_role == "container" or meta.get("container_type"):
            if require_editable:
                continue
        if require_editable and not is_editable_gdb_child(asset)[0]:
            continue
        aliases = [
            asset.name,
            meta.get("source_layer_name"),
            meta.get("source_display_name"),
            meta.get("source_group_path"),
            f"{meta.get('source_group_path')}/{meta.get('source_layer_name')}",
        ]
        best = max((_score(query, alias) for alias in aliases if alias), default=0.0)
        if best >= 0.55:
            candidates.append((best, asset))

    candidates.sort(key=lambda item: item[0], reverse=True)
    if not candidates:
        raise HTTPException(status_code=404, detail="No matching GDB target found")
    if len(candidates) > 1 and abs(candidates[0][0] - candidates[1][0]) < 0.05:
        names = [asset.name for _, asset in candidates[:5]]
        raise HTTPException(status_code=409, detail={"code": "ambiguous_target", "candidates": names})

    asset = candidates[0][1]
    editable, reason = is_editable_gdb_child(asset)
    return ResolvedGdbTarget(
        asset_id=asset.id,
        name=asset.name,
        kind=asset.kind,
        editable=editable,
        reason=reason,
        metadata=asset.metadata_ or {},
    )


def resolve_domain_label(metadata: dict[str, Any], field_name: str, value: Any) -> Any:
    fields = metadata.get("fields") if isinstance(metadata.get("fields"), list) else []
    field = next((f for f in fields if isinstance(f, dict) and _norm(f.get("name")) == _norm(field_name)), None)
    domain = field.get("domain") if isinstance(field, dict) and isinstance(field.get("domain"), dict) else None
    if not domain or domain.get("type") != "coded_value":
        return value
    for item in domain.get("values") or []:
        if isinstance(item, dict) and _norm(item.get("name")) == _norm(value):
            return item.get("code")
    return value
