"""Billing Service - Centralized cost calculation engine."""

from typing import Optional, Dict
from decimal import Decimal
from datetime import date, datetime, timezone

from app.services.config_service import config_service
from app.services.database import database_service
from app.core.logging import logger
from sqlalchemy import select, func, Date

class BillingService:
    """Master calculator for all resource consumption costs."""

    _PER_THOUSAND_USAGE_TYPES = {
        "MAPBOX_TILE",
        "VECTOR_TILE",
        "RASTER_TILE",
        "VECTOR_TILE_GATEWAY",
        "RASTER_TILE_GATEWAY",
    }

    def _normalize_billable_quantity(self, resource_type: str, quantity: int | float | Decimal) -> Decimal:
        """Normalize raw usage quantities to match configured billing units."""
        qty = Decimal(str(quantity))
        if resource_type in self._PER_THOUSAND_USAGE_TYPES:
            return qty / Decimal("1000")
        return qty

    async def get_price_at_time(self, resource_type: str, reference_date: date) -> Decimal:
        """Fetch the current unit price for a resource."""
        rates = await config_service.get_async("billing.pricing_rates") or {}
        infra = await config_service.get_async("billing.infra_components") or {}
        current_price = rates.get(resource_type) or infra.get(resource_type, 0.0)
        return Decimal(str(current_price))

    async def calculate_resource_cost(
        self,
        resource_type: str,
        quantity: int,
        reference_date: Optional[date] = None
    ) -> Decimal:
        """Calculate the cost for a specific resource consumption event.
        
        Standardizes units:
        - TILE types: quantity is raw count.
        - STORAGE types: handled via calculate_storage_cost.
        """
        if not reference_date:
            reference_date = datetime.now(timezone.utc).date()

        rate = await self.get_price_at_time(resource_type, reference_date)
        billable_quantity = self._normalize_billable_quantity(resource_type, quantity)

        # Cost is billable_quantity * unit rate, where billable_quantity respects
        # the configured pricing unit (e.g. per 1,000 tiles).
        return (billable_quantity * rate).quantize(Decimal("0.000001"))

    async def calculate_storage_cost(
        self, 
        size_bytes: int, 
        created_at: datetime, 
        deleted_at: Optional[datetime] = None,
        reference_date: Optional[date] = None
    ) -> Decimal:
        """Calculate the storage cost for a specific file for a specific day or period.
        
        Formula: (Bytes / 1024^3) * (Rate / 30 days) * duration_in_days
        """
        if not reference_date:
            reference_date = datetime.now(timezone.utc).date()

        rate = await self.get_price_at_time("GCS_STORAGE_GB_MONTH", reference_date)
        
        # Convert bytes to GB
        gb = Decimal(str(size_bytes)) / Decimal(str(1024**3))
        
        # Calculate daily rate
        daily_rate = rate / Decimal("30")

        # Determine duration
        start = created_at
        end = deleted_at or datetime.now(created_at.tzinfo or timezone.utc)
        
        if reference_date:
            # If we are calculating for a specific day
            ref_start = datetime.combine(reference_date, datetime.min.time(), tzinfo=start.tzinfo or timezone.utc)
            ref_end = datetime.combine(reference_date, datetime.max.time(), tzinfo=start.tzinfo or timezone.utc)
            
            # Intersection of [start, end] and [ref_start, ref_end]
            actual_start = max(start, ref_start)
            actual_end = min(end, ref_end)
            
            if actual_start >= actual_end:
                return Decimal("0.00")
            
            duration_seconds = (actual_end - actual_start).total_seconds()
            duration_days = Decimal(str(duration_seconds)) / Decimal("86400")
        else:
            # Calculate for total lifetime
            duration_seconds = (end - start).total_seconds()
            duration_days = Decimal(str(duration_seconds)) / Decimal("86400")

        cost = gb * daily_rate * duration_days
        return cost.quantize(Decimal("0.000001"))

    async def get_daily_infra_breakdown(self, reference_date: date, active_user_count: int) -> Dict[str, Decimal]:
      components = await config_service.get_async("billing.infra_components") or {}
      infra_breakdown = {}
      service_breakdown = {}

      infra_total = Decimal("0")
      non_infra_services = {
        "CLOUD_RUN_API",
        "CLOUD_RUN_WEB",
        "CLOUD_RUN_FLOWER",
    }

      for name, monthly_price in components.items():
        monthly_price = Decimal(str(monthly_price))

        # same logic as VM
        daily_share = (monthly_price / Decimal("3000")).quantize(Decimal("0.00000001"))
        if name in non_infra_services:
            #  NO INFRA prefix
            service_breakdown[name] = daily_share
        else:
            #  Only real infra gets INFRA_
            key = f"INFRA_{name}"
            infra_breakdown[key] = daily_share
            infra_total += daily_share

          #  Only infra total
      infra_breakdown["INFRA_TOTAL"] = infra_total

            #  Merge both
      return {
          **infra_breakdown,
          **service_breakdown
    }

    async def get_daily_infra_share(self, reference_date: date, active_user_count: int) -> Decimal:
        components = await config_service.get_async("billing.infra_components") or {}

        total_monthly = Decimal("0")
        for price in components.values():
           total_monthly += Decimal(str(price))

        daily_total = total_monthly / Decimal("30")

        return daily_total.quantize(Decimal("0.000001"))

    async def get_active_user_count(self, reference_date: date) -> int:
        """Count distinct users who were active on a specific day using their auth sessions."""
        from app.models.auth_session import UserAuthSession
        
        start_of_day = datetime.combine(reference_date, datetime.min.time(), tzinfo=timezone.utc)
        end_of_day = datetime.combine(reference_date, datetime.max.time(), tzinfo=timezone.utc)
        
        logger.debug(f"Calculating active user count for {reference_date}")
        async with database_service.get_session_maker() as db:
            stmt = (
                select(func.count(func.distinct(UserAuthSession.user_id)))
                .where(
                    UserAuthSession.last_active_at >= start_of_day,
                    UserAuthSession.last_active_at <= end_of_day,
                    UserAuthSession.is_revoked == False
                )
            )
            result = await db.execute(stmt)
            return result.scalar() or 0

    async def get_active_user_counts(self, start_date: date, end_date: date) -> dict[date, int]:
        """Return per-day active user counts for a date range in a single query."""
        from app.models.auth_session import UserAuthSession

        start_of_day = datetime.combine(start_date, datetime.min.time(), tzinfo=timezone.utc)
        end_of_day = datetime.combine(end_date, datetime.max.time(), tzinfo=timezone.utc)

        async with database_service.get_session_maker() as db:
            day_col = func.cast(UserAuthSession.last_active_at, Date).label("day")
            stmt = (
                select(day_col, func.count(func.distinct(UserAuthSession.user_id)).label("active_count"))
                .where(
                    UserAuthSession.last_active_at >= start_of_day,
                    UserAuthSession.last_active_at <= end_of_day,
                    UserAuthSession.is_revoked == False,
                )
                .group_by(day_col)
            )
            result = await db.execute(stmt)
            rows = result.all()
        return {row.day: int(row.active_count or 0) for row in rows}

# Singleton
billing_service = BillingService()
