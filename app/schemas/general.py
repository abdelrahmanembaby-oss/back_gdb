from pydantic import BaseModel, Field
from typing import TypeVar, Generic, List, Optional

T = TypeVar("T")


class PaginatedResponse(BaseModel, Generic[T]):
    items: List[T]
    total: int
    page: int
    page_size: int


class SessionNameResponse(BaseModel):
    """Response model for session creation.

    Attributes:
        name: Name of the session
    """

    name: str = Field(..., description="Name of the session", max_length=100)


class HealthResponse(BaseModel):
    """Response model for health check endpoint."""
    status: str = Field(..., description="Overall health status")
    version: str = Field(..., description="Application version")
    database: str = Field(..., description="Database connection status")
    detail: Optional[dict] = Field(None, description="Detailed component health info")
