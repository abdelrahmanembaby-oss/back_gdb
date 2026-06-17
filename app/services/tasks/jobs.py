from sqlalchemy import select
from app.services.database import database_service
from app.models.job import Job

async def get_active_jobs() -> list[Job]:
    """Fetch active Cloud Run jobs (canonical hardware tiers) from DB."""
    async with database_service.get_session_maker() as session:
        stmt = select(Job).where(Job.is_active).order_by(Job.cpu, Job.memory_mib)
        result = await session.execute(stmt)
        return list(result.scalars().all())
