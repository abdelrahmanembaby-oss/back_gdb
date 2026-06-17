from uuid import UUID
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from app.models.files import Asset, AssetStatus
from app.schemas.files import FileInfo

# Lazy-loaded agent singleton
_agent_instance = None


def get_agent():
    global _agent_instance
    if _agent_instance is None:
        from app.core.agents.graph import LangGraphAgent

        _agent_instance = LangGraphAgent()
    return _agent_instance


async def get_session_files_from_db(session_id: str) -> list[FileInfo]:
    """Fetch all assets and thematic maps associated with a session from the DB.

    Groups asset files (AssetFile) into Assets for the Agent,
    and includes MapConfigs as thematic map entries.
    """
    from app.services.database import database_service
    from app.services.assets.aliases import list_session_asset_alias_rows
    from app.models.visualization import MapConfig
    from app.services.assets.naming import derive_asset_display_name

    async with database_service.get_session_maker() as session:
        # 1. Fetch Assets with their Files eagerly loaded
        stmt = (
            select(Asset)
            .where(Asset.session_id == UUID(session_id))
            .where(Asset.status == AssetStatus.READY.value)
            .where(Asset.deleted_at.is_(None))
            .options(selectinload(Asset.files), selectinload(Asset.uploads))
        )
        result = await session.execute(stmt)
        assets = result.scalars().all()

        # 2. Fetch MapConfigs (Thematic Maps)
        map_stmt = (
            select(MapConfig)
            .where(MapConfig.session_id == UUID(session_id))
            .where(MapConfig.deleted_at.is_(None))
            .options(selectinload(MapConfig.asset))
        )
        map_result = await session.execute(map_stmt)
        map_configs = map_result.scalars().all()

    files_list = []
    alias_rows = await list_session_asset_alias_rows(session_id)
    alias_by_asset_id = {row["asset_id"]: row["alias"] for row in alias_rows}
    
    # Process Assets
    for asset in assets:
        if not asset.live_files and not asset.uploads:
            continue

        if asset.live_files:
            total_size_bytes = sum(f.size_bytes for f in asset.live_files)
        else:
            total_size_bytes = sum(u.file_size for u in asset.uploads) if asset.uploads else 0

        from app.utils.file_handling import format_file_size

        primary_format = next(
            (f.file_format for f in asset.live_files if f.file_format and f.purpose in ("data", "original")),
            None,
        )

        files_list.append(
            FileInfo(
                name=asset.name,
                display_name=derive_asset_display_name(asset.name),
                asset_id=asset.id,  # UUID object
                asset_alias=alias_by_asset_id.get(str(asset.id)),
                kind=asset.kind,
                file_format=primary_format,
                size=format_file_size(total_size_bytes),
                size_bytes=total_size_bytes,
                created_at=asset.created_at.isoformat(),
                status=asset.status,
                asset_role=asset.asset_role,
                root_asset_id=asset.root_asset_id,
                parent_asset_id=asset.parent_asset_id,
                container_asset_id=asset.container_asset_id,
                metadata=asset.metadata_ or {},
                can_map=bool(asset.pmtiles or asset.cog),
            )
        )

    # Process MapConfigs (Thematic Maps)
    for mc in map_configs:
        cfg = mc.config or {}
        col = cfg.get("column")
        map_type = cfg.get("map_type") or (cfg.get("legend") or {}).get("type") or "thematic"
        color_scheme = cfg.get("color_scheme")

        files_list.append(
            FileInfo(
                name=mc.name,
                display_name=mc.name,
                asset_id=mc.id,
                kind="thematic_map",
                file_format=map_type,
                size="N/A",
                created_at=mc.created_at.isoformat(),
                status="ready",
                metadata={
                    "column": col,
                    "color_scheme": color_scheme,
                    "base_asset_id": str(mc.asset_id),
                    "base_asset_name": mc.asset.name if mc.asset else "Unknown"
                }
            )
        )

    return files_list
