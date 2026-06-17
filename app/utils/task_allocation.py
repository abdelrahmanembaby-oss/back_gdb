"""Helpers for exposing task allocation metadata consistently."""

from __future__ import annotations

from dataclasses import dataclass
from time import monotonic
from typing import Any, Dict

from app.models.job import Job
from app.services.database import database_service

_JOB_ALLOCATION_CACHE_TTL_SECONDS = 300


@dataclass
class _CachedJobAllocation:
    expires_at: float
    payload: dict[str, Any]


_job_allocation_cache: dict[int, _CachedJobAllocation] = {}


def _get_cached_allocation(job_id: int) -> dict[str, Any] | None:
    cached = _job_allocation_cache.get(job_id)
    if not cached:
        return None
    if cached.expires_at <= monotonic():
        _job_allocation_cache.pop(job_id, None)
        return None
    return cached.payload


def _set_cached_allocation(job_id: int, payload: dict[str, Any]) -> None:
    _job_allocation_cache[job_id] = _CachedJobAllocation(
        expires_at=monotonic() + _JOB_ALLOCATION_CACHE_TTL_SECONDS,
        payload=payload,
    )


async def extract_task_allocation(task: Any) -> dict[str, Any]:
    """Return canonical allocation fields for UI / SSE payloads."""
    task_job_id = getattr(task, "job_id", None) if not isinstance(task, dict) else task.get("job_id")

    allocated_cpu = None
    allocated_mem_mib = None
    job_name = None
    machine_type = None
    provisioning_model = None

    if task_job_id is not None:
        cached = _get_cached_allocation(int(task_job_id))
        if cached is not None:
            return cached
        async with database_service.get_session_maker() as session:
            job = await session.get(Job, task_job_id)
            if job is not None:
                allocated_cpu = job.cpu
                allocated_mem_mib = job.memory_mib
                job_name = job.name
                machine_type = job.identifier if job.executor == "batch" else None
                provisioning_model = job.config.get("provisioning_model") if isinstance(job.config, dict) else None

    payload = {
        "allocated_cpu": allocated_cpu,
        "allocated_mem_mib": allocated_mem_mib,
        "job_name": job_name,
        "machine_type": machine_type,
        "provisioning_model": provisioning_model,
    }
    if task_job_id is not None:
        _set_cached_allocation(int(task_job_id), payload)
    return payload
