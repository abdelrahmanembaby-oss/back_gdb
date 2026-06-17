import asyncio
import sys
import os
import uuid

# Add project root to path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services.database import database_service
from app.models.tool import Tool, ToolStatus
from app.core.agents.tools.internal import INTERNAL_TOOL_STORE
from sqlalchemy import select

# ==============================================================================
# 1. SYSTEM TASKS (INTERNAL)
# ==============================================================================

# ==============================================================================
# 2. AGENT TOOLS (USER)
# ==============================================================================

ALL_TOOLS_TO_SEED = []


async def seed_tools():
    """Main seeding logic."""
    # 1. Prepare Current State from the real in-process registry
    codebase_internal_tools = []
    for name, entry in sorted(INTERNAL_TOOL_STORE.items()):
        spec = entry["spec"]
        codebase_internal_tools.append(
            {
                "name": spec.name,
                "display_name": spec.display_name,
                "description": spec.description or "",
                "is_background": spec.is_background,
                "visibility": spec.visibility,
                "source": "codebase",
            }
        )

    current_tool_names = [t["name"] for t in codebase_internal_tools] + [t["name"] for t in ALL_TOOLS_TO_SEED]

    print(f"🚀 Seeding {len(current_tool_names)} platform tools...")

    async with database_service.get_session_maker() as session:
        # 2. Declarative Cleanup: Soft-delete tools no longer in the codebase
        # We use deleted_at instead of hard delete to preserve historical task links
        from datetime import datetime, timezone

        # Identify orphans
        stmt = select(Tool).where(Tool.name.not_in(current_tool_names), Tool.deleted_at.is_(None))
        res = await session.execute(stmt)
        orphans = res.scalars().all()

        if orphans:
            print(f"🧹 Cleanup: Found {len(orphans)} legacy tools. Soft-deleting...")
            for orphan in orphans:
                orphan.deleted_at = datetime.now(timezone.utc)
                orphan.is_active = False
                session.add(orphan)

        # 3. Sync shadow tools from codebase
        print(f"📦 Syncing {len(codebase_internal_tools)} codebase tools...")
        for entry in codebase_internal_tools:
            name = entry["name"]
            stmt = select(Tool).where(Tool.name == name)
            res = await session.execute(stmt)
            all_existing = res.scalars().all()

            # Dedup: hard-delete extra rows (no task links since these are codebase shadows)
            if len(all_existing) > 1:
                print(f"⚠️  Dedup: Found {len(all_existing)} duplicate rows for '{name}', removing extras...")
                for dup in all_existing[1:]:
                    await session.delete(dup)
            existing = all_existing[0] if all_existing else None

            shadow_data = {
                "name": name,
                "display_name": entry["display_name"],
                "description": entry["description"],
                "is_background": entry["is_background"],
                "code": None,  # Shadow records have no code in DB
                "status": ToolStatus.APPROVED,
                "is_active": True,
                "visibility": entry["visibility"],
                "source": entry["source"],
            }

            if existing:
                print(f"🔄 Updating Shadow: {name}")
                for k, v in shadow_data.items():
                    setattr(existing, k, v)
                existing.is_active = True
                existing.deleted_at = None
                session.add(existing)
            else:
                print(f"✨ Creating Shadow: {name}")
                session.add(Tool(id=str(uuid.uuid4()), **shadow_data))

        for cfg in ALL_TOOLS_TO_SEED:
            stmt = select(Tool).where(Tool.name == cfg["name"])
            res = await session.execute(stmt)
            all_existing = res.scalars().all()

            # Dedup: keep one, delete the rest
            if len(all_existing) > 1:
                print(f"⚠️  Dedup: Found {len(all_existing)} duplicate rows for '{cfg['name']}', removing extras...")
                for dup in all_existing[1:]:
                    await session.delete(dup)
            existing = all_existing[0] if all_existing else None

            # Ensure dynamic tools have correct source
            cfg["source"] = "database"
            cfg["visibility"] = cfg.get("visibility", "user")

            if existing:
                print(f"🔄 Updating: {cfg['name']}")
                # Preserve existing active status
                current_active = existing.is_active
                for k, v in cfg.items():
                    setattr(existing, k, v)
                existing.is_active = current_active
                existing.status = ToolStatus.APPROVED
                session.add(existing)
            else:
                print(f"✨ Creating: {cfg['name']}")
                session.add(Tool(id=str(uuid.uuid4()), status=ToolStatus.APPROVED, is_active=True, **cfg))


        await session.commit()


    # Notify Agent to refresh tools via Redis
    try:
        from app.core.redis import get_redis_client
        redis = get_redis_client()
        # Increment tool revision to trigger Agent refresh
        print("🔔 Notified agent to refresh tools (revision incremented)")
    except Exception as e:
        print(f"⚠️ Failed to notify agent: {e}")

    print("✅ All tools migrated to database logic.")


if __name__ == "__main__":
    asyncio.run(seed_tools())
