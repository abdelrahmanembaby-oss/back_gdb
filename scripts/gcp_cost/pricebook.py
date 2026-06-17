"""Centralized static pricing assumptions for the standalone GCP cost report."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


# Internal reporting assumption used to convert hourly estimates into monthly estimates.
# Source: internal modeling constant, not a Google Cloud SKU.
# Verified: 2026-04-09
HOURS_PER_MONTH = Decimal("730")

# Internal binary-size conversion helper used to normalize gcloud byte counts to GiB.
# Source: IEC binary units, not a Google Cloud SKU.
# Verified: 2026-04-09
BYTES_PER_GIB = Decimal(str(1024**3))

# Cloud Run request-based services CPU active time in us-east1:
# Source: https://cloud.google.com/run/pricing
# Basis: $0.000024 per vCPU-second * 3600 seconds
# Verified: 2026-04-09
CLOUD_RUN_REQUEST_ACTIVE_VCPU_HOUR = Decimal("0.0864")

# Cloud Run request-based services CPU idle min-instance time in us-east1:
# Source: https://cloud.google.com/run/pricing
# Basis: $0.0000025 per vCPU-second * 3600 seconds
# Verified: 2026-04-09
CLOUD_RUN_REQUEST_IDLE_VCPU_HOUR = Decimal("0.009")

# Cloud Run request-based services memory time in us-east1:
# Source: https://cloud.google.com/run/pricing
# Basis: $0.0000025 per GiB-second * 3600 seconds
# Verified: 2026-04-09
CLOUD_RUN_REQUEST_MEMORY_GIB_HOUR = Decimal("0.009")

# Cloud Run jobs CPU time in us-east1:
# Source: https://cloud.google.com/run/pricing
# Basis: $0.000018 per vCPU-second * 3600 seconds
# Verified: 2026-04-09
CLOUD_RUN_JOB_VCPU_HOUR = Decimal("0.0648")

# Cloud Run jobs memory time in us-east1:
# Source: https://cloud.google.com/run/pricing
# Basis: $0.000002 per GiB-second * 3600 seconds
# Verified: 2026-04-09
CLOUD_RUN_JOB_MEMORY_GIB_HOUR = Decimal("0.0072")

# Cloud Run worker pools CPU time in us-east1:
# Source: https://cloud.google.com/run/pricing
# Basis: $0.000011244 per vCPU-second * 3600 seconds
# Verified: 2026-04-09
CLOUD_RUN_WORKER_POOL_VCPU_HOUR = Decimal("0.0404784")

# Cloud Run worker pools memory time in us-east1:
# Source: https://cloud.google.com/run/pricing
# Basis: $0.000001235 per GiB-second * 3600 seconds
# Verified: 2026-04-09
CLOUD_RUN_WORKER_POOL_MEMORY_GIB_HOUR = Decimal("0.004446")

# Cloud SQL Enterprise CPU price in us-east1:
# Source: https://cloud.google.com/sql/pricing
# Basis: Enterprise edition CPU list price in us-east1.
# Verified: 2026-04-09
CLOUD_SQL_CPU_HOUR = Decimal("0.0413")

# Cloud SQL Enterprise memory price in us-east1:
# Source: https://cloud.google.com/sql/pricing
# Basis: Enterprise edition memory list price in us-east1, per GiB-hour.
# Verified: 2026-04-09
CLOUD_SQL_MEMORY_GIB_HOUR = Decimal("0.007")

# Cloud SQL SSD storage price in us-east1:
# Source: https://cloud.google.com/sql/pricing
# Basis: SSD storage list price in us-east1, per GiB-hour.
# Verified: 2026-04-09
CLOUD_SQL_SSD_GIB_HOUR = Decimal("0.0002328767")

# Legacy Cloud SQL bundle estimate used by earlier revisions of the tool:
# Source: derived from Cloud SQL pricing at https://cloud.google.com/sql/pricing
# Basis: 1 vCPU hour + 3.75 GiB memory hour for Enterprise edition in us-east1.
# Verified: 2026-04-09
CLOUD_SQL_ENTERPRISE_BUNDLE_VCPU_HOUR = Decimal("0.06755")

# Memorystore for Redis Basic tier retained capacity in us-east1:
# Source: https://cloud.google.com/memorystore/docs/redis/pricing
# Basis: Basic tier list price per GiB-hour in us-east1.
# Verified: 2026-04-09
MEMORYSTORE_BASIC_GIB_HOUR = Decimal("0.049")

# Cloud Storage Standard regional retained storage in us-east1:
# Source: https://cloud.google.com/storage/pricing
# Basis: Standard storage, regional us-east1, per GiB-month.
# Verified: 2026-04-09
CLOUD_STORAGE_STANDARD_GIB_MONTH = Decimal("0.020")

# Artifact Registry retained storage:
# Source: https://cloud.google.com/artifact-registry/pricing
# Basis: Standard Artifact Registry storage per GiB-month.
# Verified: 2026-04-09
ARTIFACT_REGISTRY_GIB_MONTH = Decimal("0.10")

# Artifact Registry free tier allowance:
# Source: https://cloud.google.com/artifact-registry/pricing
# Basis: first 0.5 GiB free per billing account.
# Verified: 2026-04-09
ARTIFACT_REGISTRY_FREE_GIB = Decimal("0.5")

# Secret Manager active secret version charge:
# Source: https://cloud.google.com/secret-manager/pricing
# Basis: active version retention per version-month.
# Verified: 2026-04-09
SECRET_MANAGER_ACTIVE_VERSION_MONTH = Decimal("0.06")

# Persistent Disk Balanced retained capacity in us-east1:
# Source: https://cloud.google.com/compute/disks-image-pricing
# Basis: pd-balanced provisioned space per GiB-month in us-east1.
# Verified: 2026-04-09
PD_BALANCED_GIB_MONTH = Decimal("0.10")

# Cloud Load Balancing global forwarding-rule bundle:
# Source: https://cloud.google.com/load-balancing/pricing
# Basis: first five global forwarding rules cost $0.025/hour as a bundle.
# Verified: 2026-04-09
GLOBAL_FORWARDING_RULE_BUNDLE_HOUR = Decimal("0.025")

# Cloud NAT gateway uptime per attached VM-hour:
# Source: https://cloud.google.com/nat/pricing
# Basis: Public NAT gateway uptime for up to 32 assigned VM instances.
# Verified: 2026-04-09
CLOUD_NAT_VM_HOUR = Decimal("0.0014")

# Cloud NAT external IP address usage per IP-hour:
# Source: https://cloud.google.com/nat/pricing
# Basis: static or ephemeral external IP address used by a NAT gateway.
# Verified: 2026-04-09
CLOUD_NAT_IP_HOUR = Decimal("0.005")

# Compute Engine e2-medium in us-east1:
# Source: https://cloud.google.com/compute/all-pricing
# Basis: default on-demand list price for e2-medium in us-east1.
# Verified: 2026-04-09
E2_MEDIUM_HOUR = Decimal("0.03350571")

# Compute Engine E2 custom vCPU in us-east1:
# Source: https://cloud.google.com/compute/all-pricing
# Basis: default on-demand list price for custom E2 vCPU.
# Verified: 2026-04-09
E2_CUSTOM_VCPU_HOUR = Decimal("0.02290217")

# Compute Engine E2 custom memory in us-east1:
# Source: https://cloud.google.com/compute/all-pricing
# Basis: default on-demand list price for custom E2 memory, per GiB-hour.
# Verified: 2026-04-09
E2_CUSTOM_MEMORY_GIB_HOUR = Decimal("0.00306971")


@dataclass(slots=True)
class PriceEstimate:
    """Normalized monthly/hourly estimate plus provenance."""

    hourly_baseline: Decimal
    hourly_max_capacity: Decimal
    pricing_basis: str
    notes: str = ""
    pricing_source: str = "static"
    pricing_reference: str = ""

    @property
    def monthly_baseline(self) -> Decimal:
        return self.hourly_baseline * HOURS_PER_MONTH

    @property
    def monthly_max_capacity(self) -> Decimal:
        return self.hourly_max_capacity * HOURS_PER_MONTH


def to_monthly(rate_per_hour: Decimal) -> Decimal:
    """Convert an hourly rate to a monthly estimate."""
    return rate_per_hour * HOURS_PER_MONTH
