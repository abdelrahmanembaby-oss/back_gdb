from typing import AsyncGenerator
from sqlalchemy.ext.asyncio import AsyncSession
from app.services.database import database_service

async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """Dependency for getting an async database session."""
    async with database_service.session_maker() as session:
        yield session
