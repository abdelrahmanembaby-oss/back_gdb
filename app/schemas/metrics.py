from datetime import date
from typing import Any, Dict, Optional
from uuid import UUID
from pydantic import BaseModel, Field
from app.constants.resource_usage import ResourceUsageType

class ResourceUsageReportRequest(BaseModel):
    """Request model for reporting resource usage."""
    session_id: Optional[UUID] = Field(None, description="The session context for this usage")
    resource_type: ResourceUsageType = Field(..., description="The type of resource consumed")
    quantity: int = Field(..., gt=0, description="The amount consumed")
    metadata: Optional[Dict[str, Any]] = Field(None, description="Optional metadata for the consumption")

class ResourceUsageResponse(BaseModel):
    """Standard success response for usage reporting."""
    status: str = "success"
    message: str

class UserUsageSummary(BaseModel):
    user_id: UUID
    email: str
    total_quantity: int
    resource_type: str

class DailyUsageSummary(BaseModel):
    usage_date: date
    total_quantity: int
    resource_type: str

class UsageCostBreakdown(BaseModel):
    total_usd: float
    breakdown: Dict[str, float] = Field(default_factory=dict, description="USD costs per component")
    usage: Dict[str, float] = Field(default_factory=dict, description="Raw quantities per component")
    storage_by_session: Dict[str, Dict[str, Any]] = Field(default_factory=dict, description="Storage costs per session")

class UsageCostSummaryResponse(BaseModel):
    user_id: UUID
    period_start: date
    period_end: date
    summary: UsageCostBreakdown

class StorageFileDetail(BaseModel):
    file_id: str
    size_bytes: int
    created_at: date
    deleted_at: Optional[date]
    cost: float