from fastapi import APIRouter, Depends, Query, HTTPException
from sqlalchemy import select, func
from typing import List
from app.models.user import User
from app.models.job import Job
from app.models.task import Task
from app.utils.auth import require_role
from app.services.database import database_service
from app.schemas.dev import (
    JobResponse,
    JobCreateRequest,
    JobUpdateRequest,
    JobDefaultsResponse
)

router = APIRouter()

@router.get("/config/defaults", response_model=JobDefaultsResponse)
async def get_job_defaults(user: User = Depends(require_role("admin", "super_admin", "developer"))):
    """Return default pricing rates and configuration for the job creation UI."""
    return JobDefaultsResponse(
        cpu_rate=0.00001800,
        mem_rate=0.00000200,
        ssd_rate=0.0000000304,
        base_fee=0.0,
        default_memory_mib=2048,
        default_cpu=1.0
    )


@router.get("/jobs", response_model=List[JobResponse])
async def get_jobs(active_only: bool = Query(False), user: User = Depends(require_role("admin", "super_admin", "developer"))):
    async with database_service.get_session_maker() as session:
        task_counts = select(Task.job_id, func.count(Task.id).label("count")).group_by(Task.job_id).subquery()
        stmt = select(Job, func.coalesce(task_counts.c.count, 0).label("task_count")).outerjoin(task_counts, Job.id == task_counts.c.job_id)
        if active_only:
            stmt = stmt.where(Job.is_active)
        result = await session.execute(stmt.order_by(Job.cpu, Job.memory_mib))
        rows, enriched = result.all(), []
        for job, count in rows:
            jr = JobResponse.model_validate(job)
            jr.task_count = count
            enriched.append(jr)
        return enriched


@router.post("/jobs", response_model=JobResponse)
async def create_job(payload: JobCreateRequest, user: User = Depends(require_role("admin", "super_admin"))):
    async with database_service.get_session_maker() as session:
        if (await session.execute(select(Job).where(Job.name == payload.name))).scalars().first():
            raise HTTPException(status_code=400, detail="Job exists")
        job = Job(**payload.model_dump())
        session.add(job)
        await session.commit()
        await session.refresh(job)
        return job


@router.put("/jobs/{job_id}", response_model=JobResponse)
async def update_job(job_id: int, payload: JobUpdateRequest, user: User = Depends(require_role("admin", "super_admin"))):
    async with database_service.get_session_maker() as session:
        job = await session.get(Job, job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        for k, v in payload.model_dump(exclude_unset=True).items():
            setattr(job, k, v)
        session.add(job)
        await session.commit()
        await session.refresh(job)
        return job


@router.delete("/jobs/{job_id}")
async def delete_job(job_id: int, user: User = Depends(require_role("admin", "super_admin"))):
    async with database_service.get_session_maker() as session:
        job = await session.get(Job, job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        await session.delete(job)
        await session.commit()
        return {"message": "Job deleted"}
