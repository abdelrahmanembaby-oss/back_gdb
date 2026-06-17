from datetime import datetime, timezone, date, timedelta
from typing import List
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy import select, func, desc, Date, or_

from app.api.v1.auth import get_current_user
from app.utils.auth import require_role
from app.core.logging import logger
from app.models.user import User
from app.models.resource_usage import ResourceUsage
from app.schemas.metrics import (
    ResourceUsageReportRequest, 
    ResourceUsageResponse,
    UserUsageSummary,
    DailyUsageSummary,
    UsageCostSummaryResponse,
    UsageCostBreakdown
)
from app.services.database import database_service
from app.constants.resource_usage import ResourceUsageType
from app.services.billing_service import billing_service

router = APIRouter()

@router.post("/usage/report", response_model=ResourceUsageResponse)
async def report_usage(
    payload: ResourceUsageReportRequest,
    user: User = Depends(get_current_user)
):
    """Report resource consumption (e.g. Mapbox tiles).
    
    Uses an atomic upsert to increment usage for the current day/session bucket.
    Cost calculation is handled by BillingService.
    """
    try:
        today = datetime.now(timezone.utc).date()
        
        # Prepare the upsert statement
        stmt = insert(ResourceUsage).values(
            user_id=user.id,
            session_id=payload.session_id,
            resource_type=payload.resource_type.value,
            quantity=payload.quantity,
            usage_date=today,
            metadata_=payload.metadata or {}
        )
        
        # Define what to do on conflict (increment the existing quantity)
        upsert_stmt = stmt.on_conflict_do_update(
            constraint='_resource_usage_daily_bucket_uc',
            set_={
                ResourceUsage.quantity: ResourceUsage.quantity + payload.quantity,
                ResourceUsage.metadata_: payload.metadata or {}, 
                ResourceUsage.updated_at: datetime.now(timezone.utc)
            }
        )
        
        async with database_service.get_session_maker() as session:
            await session.execute(upsert_stmt)
            await session.commit()
            
        logger.info(
            "resource_usage_reported",
            user_id=str(user.id),
            resource_type=payload.resource_type.value,
            quantity=payload.quantity
        )
        
        return ResourceUsageResponse(message=f"Successfully reported {payload.quantity} {payload.resource_type.value} units")

    except Exception as e:
        logger.error("resource_usage_report_failed", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to report resource usage")

@router.get("/summary/users", response_model=List[UserUsageSummary])
async def get_user_usage_summary(
    resource_type: ResourceUsageType = Query(ResourceUsageType.MAPBOX_TILE),
    include_all_users: bool = Query(False),
    user: User = Depends(require_role("admin", "super_admin"))
):
    """Get total resource consumption per user."""
    try:
            if include_all_users:
                stmt = (
                    select(
                        User.id.label("user_id"),
                        User.email,
                        func.coalesce(func.sum(ResourceUsage.quantity), 0).label("total_quantity"),
                        ResourceUsage.resource_type
                    )
                    .outerjoin(ResourceUsage, ResourceUsage.user_id == User.id)
                    .where(
                        or_(
                            ResourceUsage.resource_type == resource_type.value,
                            ResourceUsage.resource_type.is_(None)
                         )
                    )
                    .group_by(User.id, User.email, ResourceUsage.resource_type)
                    .order_by(desc("total_quantity"))
                   )
            else:
              stmt = (
                    select(
                        User.id.label("user_id"),
                        User.email,
                        func.sum(ResourceUsage.quantity).label("total_quantity"),
                        ResourceUsage.resource_type
                      )
                    .join(User, ResourceUsage.user_id == User.id)
                    .where(ResourceUsage.resource_type == resource_type.value)
                    .group_by(User.id, User.email, ResourceUsage.resource_type)
                    .order_by(desc("total_quantity"))
                          )
                
        
            async with database_service.get_session_maker() as session:
               result = await session.execute(stmt)
               return [
                  UserUsageSummary(
                    user_id=row.user_id,
                    email=row.email,
                    total_quantity=row.total_quantity,
                    resource_type=row.resource_type
                ) for row in result
            ]
    except Exception as e:
        logger.error("get_user_usage_summary_failed", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch user usage summary")

@router.get("/summary/daily", response_model=List[DailyUsageSummary])
async def get_daily_usage_summary(
    resource_type: ResourceUsageType = Query(ResourceUsageType.MAPBOX_TILE),
    days: int = Query(30, ge=1, le=90),
    user: User = Depends(require_role("admin", "super_admin"))
):
    """Get daily resource consumption trends."""
    try:
        stmt = (
            select(
                ResourceUsage.usage_date,
                func.sum(ResourceUsage.quantity).label("total_quantity"),
                ResourceUsage.resource_type
            )
            .where(ResourceUsage.resource_type == resource_type.value)
            .group_by(ResourceUsage.usage_date, ResourceUsage.resource_type)
            .order_by(desc(ResourceUsage.usage_date))
            .limit(days)
        )
        
        async with database_service.get_session_maker() as session:
            result = await session.execute(stmt)
            return [
                DailyUsageSummary(
                    usage_date=row.usage_date,
                    total_quantity=row.total_quantity,
                    resource_type=row.resource_type
                ) for row in result
            ]
    except Exception as e:
        logger.error("get_daily_usage_summary_failed", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch daily usage summary")

@router.get("/users/base")
async def get_all_users(
    admin: User = Depends(require_role("admin", "super_admin"))
):
    """Return all users (base list for reports)"""
    try:
        async with database_service.get_session_maker() as session:
            result = await session.execute(
                select(
                    User.id,
                    User.email,
                    User.first_name,
                    User.last_name
                )
            )

            users = result.all()

            return [
                {
                    "id": row.id,
                    "email": row.email,
                    "full_name": f"{row.first_name or ''} {row.last_name or ''}".strip(),
                }
                for row in users
            ]

    except Exception as e:
        logger.error("get_all_users_failed", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch users")

@router.get("/usage/summary", response_model=UsageCostSummaryResponse)
async def get_usage_cost_summary(
    user_id: UUID,
    start_date: date = Query(...),
    end_date: date = Query(...),
    admin: User = Depends(require_role("admin", "super_admin"))
):
    """Get a historically accurate financial summary for a user across a date range.
    
    Optimized: Uses SQL aggregations and bulk math instead of per-day Python loops.
    """
    try:
        from app.models.task import Task
        from app.models.session import Session
        from app.models.files import Asset, AssetFile
        from decimal import Decimal
        from datetime import datetime, time, timezone
        
        breakdown = {}
        total_usd = Decimal("0.00")
        
        # 1. Prepare bounds for SQL (Inclusive of full days)
        start_dt = datetime.combine(start_date, time.min, tzinfo=timezone.utc)
        end_dt = datetime.combine(end_date, time.max, tzinfo=timezone.utc)
        GATEWAY_MAPPING = {
                 "VECTOR_TILE": "VECTOR_TILE_GATEWAY",
                 "RASTER_TILE": "RASTER_TILE_GATEWAY",
           }
        async with database_service.get_session_maker() as session:
            # 🚀 1. Bulk Calculate Tile Costs
            usage_stmt = (
                select(ResourceUsage.resource_type, func.sum(ResourceUsage.quantity).label("total_qty"))
                .where(
                    ResourceUsage.user_id == user_id,
                    ResourceUsage.usage_date >= start_date,
                    ResourceUsage.usage_date <= end_date
                )
                .group_by(ResourceUsage.resource_type)
            )
            usage_res = await session.execute(usage_stmt)
            usage_quantities = {}
            for r_type, qty in usage_res.all():
                cost = await billing_service.calculate_resource_cost(r_type, int(qty), reference_date=end_date)
                breakdown[r_type] = breakdown.get(r_type, Decimal("0.00")) + cost
                usage_quantities[r_type] = float(qty)
                total_usd += cost

                if r_type in GATEWAY_MAPPING:
                    gateway_type = GATEWAY_MAPPING[r_type]

                    gateway_cost = await billing_service.calculate_resource_cost(
                    gateway_type, int(qty), reference_date=end_date
               )

                    breakdown[gateway_type] = breakdown.get(gateway_type, Decimal("0.00")) + gateway_cost

                    # same tiles count
                    usage_quantities[gateway_type] = float(qty)

                    total_usd += gateway_cost

            # 🚀 2. Bulk Add Task Costs
            task_stmt = (
                select(func.sum(Task.estimated_cost))
                .where(
                    Task.session_id.in_(
                        select(Session.id).where(Session.user_id == user_id)
                    ),
                    Task.created_at >= start_dt,
                    Task.created_at <= end_dt,
                    Task.status == "SUCCESS"
                )
            )
            task_res = await session.execute(task_stmt)
            task_total = task_res.scalar() or Decimal("0.00")
            if task_total > 0:
                breakdown["GIS_TASKS"] = Decimal(str(task_total))
                total_usd += Decimal(str(task_total))

            # 🚀 3. Bulk Add Storage Costs (Overlapping Interval Math)
            # We calculate cost = GB * (Rate / 30) * OverlapDays
            rate = await billing_service.get_price_at_time("GCS_STORAGE_GB_MONTH", end_date)
            daily_rate_per_gb = rate / Decimal("30")
            
            # SQL logic for overlap of [file_created, file_deleted] and [report_start, report_end]
            # Duration = extract(epoch from (LEAST(deleted_at, end_dt) - GREATEST(created_at, start_dt))) / 86400
            files_stmt = (
                select(
                    Asset.session_id,
                    AssetFile.id,
                    AssetFile.size_bytes,
                    func.least(func.coalesce(AssetFile.deleted_at, end_dt), end_dt).label("actual_end"),
                    func.greatest(AssetFile.created_at, start_dt).label("actual_start")
                )
                .join(Asset, AssetFile.asset_id == Asset.id)
                .where(
                    Asset.user_id == user_id,
                    AssetFile.purpose.in_(["data", "viz"]),
                    AssetFile.created_at <= end_dt,
                    or_(AssetFile.deleted_at.is_(None), AssetFile.deleted_at >= start_dt)
                )
            )
            files_res = await session.execute(files_stmt)
            storage_total = Decimal("0.00")
            storage_by_session = {}

            for row in files_res.all():
                sid_str = str(row.session_id)
                duration_td = row.actual_end - row.actual_start
                duration_days = Decimal(str(max(0.0, duration_td.total_seconds() / 86400.0)))
                
                gb = Decimal(str(row.size_bytes or 0)) / Decimal(str(1024**3))
                file_cost = (gb * daily_rate_per_gb * duration_days).quantize(Decimal("0.000001"))
                
                if file_cost > 0:
                    storage_total += file_cost
                    if sid_str not in storage_by_session:
                        storage_by_session[sid_str] = {"cost": Decimal("0.00"), "files": 0, "file_details": []}
                    storage_by_session[sid_str]["cost"] += file_cost
                    storage_by_session[sid_str]["files"] += 1
                    storage_by_session[sid_str]["file_details"].append({
                           "file_id": str(row.id),
                           "size_bytes": row.size_bytes,
                           "created_at": row.actual_start,   # clipped start
                           "deleted_at": row.actual_end if row.actual_end != end_dt else None,
                            "cost": float(file_cost)
                               })
            if storage_total > 0:
                breakdown[ResourceUsageType.GCS_STORAGE_GB_MONTH.value] = storage_total
                total_usd += storage_total

            # 🚀 4. Bulk Add Infrastructure Share
            # Instead of daily loops, we multiply the single daily breakdown by the number of days.
            num_days = (end_date - start_date).days + 1
            # We use a dummy count of 1 since the share is fixed per user per day in current logic
            infra_daily = await billing_service.get_daily_infra_breakdown(end_date, 1)
            for k, v in infra_daily.items():
                cost = v * Decimal(str(num_days))
                breakdown[k] = breakdown.get(k, Decimal("0.00")) + cost
                if k == "INFRA_TOTAL":
                    total_usd += cost

        return UsageCostSummaryResponse(
            user_id=user_id,
            period_start=start_date,
            period_end=end_date,
            summary=UsageCostBreakdown(
                total_usd=float(total_usd),
                breakdown={k: float(v) for k, v in breakdown.items()},
                usage=usage_quantities,
                storage_by_session={
                        sid: {
                            "cost": float(d["cost"]),
                            "files": d["files"],
                            "file_details": d.get("file_details", [])
                            }
                        for sid, d in storage_by_session.items()
}
            )
        )

    except Exception as e:
        logger.error("get_usage_cost_summary_failed", error=str(e), exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to generate cost summary: {str(e)}")
