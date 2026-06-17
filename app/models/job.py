"""Job model for provider-agnostic task execution templates."""

from typing import TYPE_CHECKING, List, Optional, Dict, Any
from sqlalchemy import String, Integer, Float, Boolean
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.dialects.postgresql import JSONB
from app.models.base import Base, InternalBaseModel

if TYPE_CHECKING:
    from app.models.task import Task


class Job(Base, InternalBaseModel):
    """Execution template for background tasks.

    Attributes:
        id: Unique identifier (Integer PK).
        name: Logical name (e.g., 'preprocess_raster_heavy').
        executor: The execution backend (e.g., 'cloud_run', 'celery').
        identifier: The provider-specific handle (e.g., GCP Job Name, Celery Queue).

        # Resource footprint (used for cost estimation)
        cpu: vCPU allocation.
        memory_mib: Memory allocation.

        # Pricing configuration (Agnostic rates)
        cpu_price_per_sec: Cost per vCPU per second.
        memory_price_per_sec: Cost per GiB per second.
        base_fee: Flat fee per execution (e.g. for serverless start).

        config: Extra provider-specific metadata.
    """
    __tablename__ = "job"

    name: Mapped[str] = mapped_column(String, unique=True, index=True, nullable=False)

    executor: Mapped[str] = mapped_column(String, index=True, nullable=False) # cloud_run | celery | modal etc
    identifier: Mapped[str] = mapped_column(String, index=True, nullable=False) # GCP Job Name or Queue Name

    cpu: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    memory_mib: Mapped[int] = mapped_column(Integer, default=2048, nullable=False)

    # Rates
    cpu_price_per_sec: Mapped[float] = mapped_column(Float, default=0.00002400, nullable=False)
    memory_price_per_sec: Mapped[float] = mapped_column(Float, default=0.00000250, nullable=False)
    ssd_price_per_gb_sec: Mapped[float] = mapped_column(Float, default=0.0000000304, nullable=False) # Verified rate for Standard Local SSD
    base_fee: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)

    ssd_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False) # Number of 375GB Local SSD units attached

    config: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSONB, default=dict, nullable=True)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    @property
    def md_row(self) -> str:
        """Format the job tier as a Markdown table row for the Agent prompt."""
        ram_gb = round(self.memory_mib / 1024, 1)
        ssd_info = f" | {self.ssd_count * 375}GB SSD" if self.ssd_count > 0 else ""
        return f"| `{self.name}` | {self.cpu} | {ram_gb} GiB{ssd_info} |"

    # Relationships
    tasks: Mapped[List["Task"]] = relationship(back_populates="job")
