import asyncio
import logging
from sqlalchemy import text
from sqlalchemy.engine.url import make_url
from app.services.database import database_service
from app.core.config import settings

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def _database_name() -> str:
    url = make_url(settings.database.postgres_url)
    return url.database or "<unknown>"


async def nuke_db():
    """Drops and recreates the public schema to fully reset the database."""
    if not settings.database.postgres_url:
        raise RuntimeError("POSTGRES_URL is not configured")

    db_name = _database_name()
    logger.warning("Preparing to nuke database '%s' by dropping schema 'public'", db_name)

    confirm = input(f"Type '{db_name}' to confirm destructive reset: ").strip()
    if confirm != db_name:
        logger.info("Confirmation mismatch. Aborting.")
        return

    logger.info("Starting database nuke for '%s'...", db_name)

    async with database_service.engine.begin() as conn:
        # Best-effort: terminate other sessions so local dev lock contention
        # does not block schema reset.
        await conn.execute(
            text(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = current_database()
                  AND pid <> pg_backend_pid()
                """
            )
        )
        # Drop public schema
        await conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        # Recreate public schema
        await conn.execute(text("CREATE SCHEMA public"))
        # Restore permissions
        await conn.execute(text("GRANT ALL ON SCHEMA public TO public"))
        await conn.execute(text("GRANT ALL ON SCHEMA public TO postgres"))

    await database_service.dispose()
    logger.info("Database nuke complete for '%s'. Run migrations + seeders next.", db_name)


if __name__ == "__main__":
    asyncio.run(nuke_db())
