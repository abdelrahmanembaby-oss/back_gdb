from fastapi import APIRouter, Depends, Query, HTTPException, Request
from sqlalchemy import select, func
import sqlalchemy as sa
from typing import List, Optional
import hmac
from datetime import datetime, timezone

from app.models.user import User
from app.models.dependency import DependencyRegistry, DependencyStatus, DependencyCategory
from app.models.dependency_usage_log import DependencyUsageLog
from app.utils.auth import require_role
from app.services.database import database_service
from app.core.config import settings
from app.schemas.dev import (
    DependencyResponse,
    DependencyCreateRequest,
    DependencyUpdateRequest,
    PaginatedDependencyResponse,
    PaginatedDependencyUsageLogResponse,
    PackagePolicyCheckRequest,
    PackagePolicyCheckResponse,
    PackageReportRequest
)

router = APIRouter()

def _normalize_dependency_name(name: str) -> str:
    return name.strip()


async def _create_dependency_usage_log(
    session,
    dependency: DependencyRegistry,
    payload: PackageReportRequest,
    action_override: Optional[str] = None,
    blocked_reason: Optional[str] = None,
) -> None:
    session.add(
        DependencyUsageLog(
            dependency_id=dependency.id,
            dependency_name_snapshot=dependency.name,
            action=action_override or payload.action,
            purpose=payload.purpose,
            prompt_excerpt=payload.prompt_excerpt,
            version_hint=(payload.version_hints or {}).get(dependency.name),
            blocked_reason=blocked_reason,
            user_id=payload.user_id,
            session_id=payload.session_id,
        )
    )


@router.get("", response_model=PaginatedDependencyResponse)
async def get_dependencies(
    category: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    q: Optional[str] = Query(None),
    user: User = Depends(require_role("admin", "super_admin", "developer"))
):
    offset = (page - 1) * page_size
    async with database_service.get_session_maker() as session:
        query = select(DependencyRegistry)
        if category:
            query = query.where(DependencyRegistry.category == category)
        if status:
            query = query.where(DependencyRegistry.status == status)
        if q:
            query = query.where(func.lower(DependencyRegistry.name).like(f"%{q.strip().lower()}%"))
        
        total = (await session.execute(select(func.count()).select_from(query.subquery()))).scalar_one()
        result = await session.execute(
            query.order_by(
                DependencyRegistry.usage_count.desc(),
                DependencyRegistry.last_reported_at.desc(),
                DependencyRegistry.name.asc(),
            ).offset(offset).limit(page_size)
        )
        return {"items": result.scalars().all(), "total": total, "page": page, "page_size": page_size}


@router.get("/{dependency_id}/logs", response_model=PaginatedDependencyUsageLogResponse)
async def get_dependency_logs(
    dependency_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user: User = Depends(require_role("admin", "super_admin", "developer")),
):
    offset = (page - 1) * page_size
    async with database_service.get_session_maker() as session:
        dep = await session.get(DependencyRegistry, dependency_id)
        if not dep:
            raise HTTPException(status_code=404, detail="Dependency not found")

        query = select(DependencyUsageLog).where(DependencyUsageLog.dependency_id == dependency_id)
        total = (await session.execute(select(func.count()).select_from(query.subquery()))).scalar_one()
        result = await session.execute(
            query.order_by(DependencyUsageLog.created_at.desc()).offset(offset).limit(page_size)
        )

        return {
            "items": result.scalars().all(),
            "total": total,
            "page": page,
            "page_size": page_size,
        }


@router.patch("/{dependency_id}", response_model=DependencyResponse)
async def update_dependency(
    dependency_id: int,
    payload: DependencyUpdateRequest,
    user: User = Depends(require_role("admin", "super_admin", "developer"))
):
    async with database_service.get_session_maker() as session:
        dep = await session.get(DependencyRegistry, dependency_id)
        if not dep:
            raise HTTPException(status_code=404, detail="Dependency not found")
        if payload.status is not None:
            dep.status = payload.status
        if payload.category is not None:
            dep.category = payload.category
        if payload.license is not None:
            dep.license = payload.license
        if payload.citation is not None:
            dep.citation = payload.citation
        if payload.rejection_reason is not None:
            dep.rejection_reason = payload.rejection_reason
        if payload.links is not None:
            dep.links = payload.links
        session.add(dep)
        await session.commit()
        await session.refresh(dep)
        return dep


@router.post("", response_model=DependencyResponse)
async def create_dependency(
    payload: DependencyCreateRequest,
    user: User = Depends(require_role("admin", "super_admin", "developer"))
):
    """Manually register a new dependency in the registry."""
    async with database_service.get_session_maker() as session:
        payload.name = payload.name.strip().lower()
        stmt = select(DependencyRegistry).where(DependencyRegistry.name == payload.name)
        res = await session.execute(stmt)
        if res.scalars().first():
            raise HTTPException(status_code=400, detail=f"Dependency '{payload.name}' already exists")

        new_dep = DependencyRegistry(
            name=payload.name,
            category=payload.category,
            status=payload.status,
            license=payload.license,
            citation=payload.citation,
            version_hint=payload.version_hint,
            links=payload.links,
        )
        session.add(new_dep)
        await session.commit()
        await session.refresh(new_dep)
        return new_dep


@router.delete("/{dependency_id}")
async def delete_dependency(
    dependency_id: int,
    user: User = Depends(require_role("admin", "super_admin", "developer"))
):
    """Delete an entry from the governance registry."""
    async with database_service.get_session_maker() as session:
        dep = await session.get(DependencyRegistry, dependency_id)
        if not dep:
            raise HTTPException(status_code=404, detail="Dependency not found")
        await session.delete(dep)
        await session.commit()
        return {"status": "ok", "message": f"Dependency {dependency_id} deleted"}


# Internal Policy/Usage endpoints
@router.post("/internal/packages/check-policy", response_model=PackagePolicyCheckResponse)
async def check_package_policy(request: Request, payload: PackagePolicyCheckRequest):
    token = request.headers.get("X-Internal-Token")
    if not token or not hmac.compare_digest(token, settings.auth.internal_task_update_token):
        raise HTTPException(status_code=401, detail="Unauthorized")

    normalized = [_normalize_dependency_name(pkg) for pkg in payload.packages if pkg and pkg.strip()]
    if not normalized:
        return {"items": []}

    async with database_service.get_session_maker() as session:
        stmt = select(DependencyRegistry).where(
            DependencyRegistry.category == DependencyCategory.PACKAGE.value,
            DependencyRegistry.name.in_(normalized),
        )
        rows = (await session.execute(stmt)).scalars().all()
        found = {row.name: row for row in rows}

        items = []
        for pkg in normalized:
            dep = found.get(pkg)
            if dep:
                items.append(
                    {
                        "name": dep.name,
                        "status": dep.status,
                        "rejection_reason": dep.rejection_reason,
                        "exists": True,
                    }
                )
            else:
                items.append(
                    {
                        "name": pkg,
                        "status": None,
                        "rejection_reason": None,
                        "exists": False,
                    }
                )

        return {"items": items}


@router.post("/internal/packages/report-usage")
async def report_package_usage(request: Request, payload: PackageReportRequest):
    token = request.headers.get("X-Internal-Token")
    if not token or not hmac.compare_digest(token, settings.auth.internal_task_update_token):
        raise HTTPException(status_code=401, detail="Unauthorized")

    if payload.action != "install_success":
        return {
            "status": "ok",
            "added": 0,
            "updated": 0,
            "skipped": len(payload.packages or []),
        }

    normalized = [_normalize_dependency_name(pkg) for pkg in payload.packages if pkg and pkg.strip()]
    if not normalized:
        return {"status": "ok", "added": 0, "updated": 0}

    added = 0
    updated = 0
    now = datetime.now(timezone.utc)

    async with database_service.get_session_maker() as session:
        for pkg in normalized:
            stmt = select(DependencyRegistry).where(
                DependencyRegistry.name == pkg,
                DependencyRegistry.category == DependencyCategory.PACKAGE.value,
            )
            existing = (await session.execute(stmt)).scalars().first()

            if existing:
                new_version_hint = existing.version_hint
                if payload.version_hints and payload.version_hints.get(pkg):
                    new_version_hint = payload.version_hints[pkg]

                await session.execute(
                    sa.update(DependencyRegistry)
                    .where(DependencyRegistry.id == existing.id)
                    .values(
                        usage_count=DependencyRegistry.usage_count + 1,
                        last_reported_at=now,
                        version_hint=new_version_hint,
                    )
                )
                await session.flush()
                await session.refresh(existing)

                log_action = payload.action
                blocked_reason = None
                if existing.status == DependencyStatus.REJECTED.value and payload.action != "blocked_rejected":
                    log_action = "blocked_rejected"
                    blocked_reason = existing.rejection_reason or "Dependency is rejected by admin policy"

                await _create_dependency_usage_log(
                    session=session,
                    dependency=existing,
                    payload=payload,
                    action_override=log_action,
                    blocked_reason=blocked_reason,
                )
                updated += 1
            else:
                dep = DependencyRegistry(
                    name=pkg,
                    category=DependencyCategory.PACKAGE.value,
                    status=DependencyStatus.PENDING.value,
                    usage_count=1,
                    version_hint=(payload.version_hints or {}).get(pkg),
                )
                session.add(dep)
                await session.flush()

                await _create_dependency_usage_log(
                    session=session,
                    dependency=dep,
                    payload=payload,
                )
                added += 1

        await session.commit()

    return {"status": "ok", "added": added, "updated": updated}
