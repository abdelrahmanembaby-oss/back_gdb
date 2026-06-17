"""Pricing providers for static pricebook and Google Cloud Pricing API."""

from __future__ import annotations

import atexit
import json
import os
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from scripts.gcp_cost.configuration import REPO_ROOT
from scripts.gcp_cost.pricebook import (
    ARTIFACT_REGISTRY_FREE_GIB,
    ARTIFACT_REGISTRY_GIB_MONTH,
    CLOUD_NAT_IP_HOUR,
    CLOUD_NAT_VM_HOUR,
    CLOUD_RUN_JOB_MEMORY_GIB_HOUR,
    CLOUD_RUN_JOB_VCPU_HOUR,
    CLOUD_RUN_REQUEST_ACTIVE_VCPU_HOUR,
    CLOUD_RUN_REQUEST_IDLE_VCPU_HOUR,
    CLOUD_RUN_REQUEST_MEMORY_GIB_HOUR,
    CLOUD_RUN_WORKER_POOL_MEMORY_GIB_HOUR,
    CLOUD_RUN_WORKER_POOL_VCPU_HOUR,
    CLOUD_SQL_CPU_HOUR,
    CLOUD_SQL_ENTERPRISE_BUNDLE_VCPU_HOUR,
    CLOUD_SQL_MEMORY_GIB_HOUR,
    CLOUD_SQL_SSD_GIB_HOUR,
    CLOUD_STORAGE_STANDARD_GIB_MONTH,
    E2_CUSTOM_MEMORY_GIB_HOUR,
    E2_CUSTOM_VCPU_HOUR,
    E2_MEDIUM_HOUR,
    GLOBAL_FORWARDING_RULE_BUNDLE_HOUR,
    HOURS_PER_MONTH,
    MEMORYSTORE_BASIC_GIB_HOUR,
    PD_BALANCED_GIB_MONTH,
    SECRET_MANAGER_ACTIVE_VERSION_MONTH,
)


class PricingError(RuntimeError):
    """Raised when a price cannot be resolved."""


@dataclass(slots=True)
class RateQuote:
    """Resolved unit rate plus provenance."""

    rate: Decimal
    unit: str
    source: str
    reference: str


def parse_decimal(value: Any, default: str = "0") -> Decimal:
    """Convert a value into Decimal safely."""
    if value in (None, ""):
        return Decimal(default)
    return Decimal(str(value))


def money_to_decimal(payload: dict[str, Any]) -> Decimal:
    """Convert a Google Money object to Decimal dollars."""
    units = parse_decimal(payload.get("units", "0"))
    nanos = parse_decimal(payload.get("nanos", "0")) / Decimal("1000000000")
    return units + nanos


def join_references(*quotes: RateQuote) -> str:
    """Join provenance strings for CSV output."""
    parts: list[str] = []
    seen: set[str] = set()
    for quote in quotes:
        if not quote.reference or quote.reference in seen:
            continue
        seen.add(quote.reference)
        parts.append(quote.reference)
    return " ; ".join(parts)


def convert_usage_rate(rate: Decimal, usage_unit: str, target_unit: str) -> Decimal:
    """Convert Pricing API usage units into the units used by the estimator."""
    normalized = usage_unit.lower().strip()
    if normalized in {"s", "sec", "second", "vcpu.s", "vcpu-sec", "vcpu-second"}:
        if target_unit == "hour":
            return rate * Decimal("3600")
        raise PricingError(f"Unsupported conversion from {usage_unit} to {target_unit}")
    if normalized in {
        "giby.s",
        "giby-sec",
        "giby-second",
        "gib.s",
        "gib-sec",
        "gib-second",
        "gb.s",
        "gb-sec",
        "gb-second",
        "gibibyte.s",
        "gibibytes.s",
    }:
        if target_unit == "gib_hour":
            return rate * Decimal("3600")
        raise PricingError(f"Unsupported conversion from {usage_unit} to {target_unit}")
    if normalized in {"h", "hour"}:
        if target_unit == "hour":
            return rate
        if target_unit == "month":
            return rate * HOURS_PER_MONTH
        if target_unit == "gib_hour":
            return rate
        if target_unit == "gib_month":
            return rate * HOURS_PER_MONTH
        raise PricingError(f"Unsupported conversion from {usage_unit} to {target_unit}")
    if normalized in {"mo", "month", "version", "version-month"}:
        if target_unit == "month":
            return rate
        if target_unit == "hour":
            return rate / HOURS_PER_MONTH
        if target_unit == "gib_month":
            return rate
        if target_unit == "gib_hour":
            return rate / HOURS_PER_MONTH
        raise PricingError(f"Unsupported conversion from {usage_unit} to {target_unit}")
    if normalized in {"giby.mo", "gib.mo", "gb.mo", "gibibyte.mo", "gibibytes.mo"}:
        if target_unit == "gib_month":
            return rate
        if target_unit == "gib_hour":
            return rate / HOURS_PER_MONTH
        raise PricingError(f"Unsupported conversion from {usage_unit} to {target_unit}")
    if normalized in {"giby.h", "gib.h", "gb.h", "gibibyte.h", "gibibytes.h"}:
        if target_unit == "gib_hour":
            return rate
        if target_unit == "gib_month":
            return rate * HOURS_PER_MONTH
        raise PricingError(f"Unsupported conversion from {usage_unit} to {target_unit}")
    if normalized in {"count.mo", "version.mo"}:
        if target_unit == "month":
            return rate
        if target_unit == "hour":
            return rate / HOURS_PER_MONTH
        raise PricingError(f"Unsupported conversion from {usage_unit} to {target_unit}")
    raise PricingError(f"Unsupported Pricing API usage unit: {usage_unit}")


class StaticPricingProvider:
    """Static provider backed by pricebook.py."""

    source_name = "static"

    def cloud_storage_standard_gib_month(self, region: str) -> RateQuote:
        return RateQuote(
            CLOUD_STORAGE_STANDARD_GIB_MONTH,
            "gib_month",
            self.source_name,
            "Static pricebook: Cloud Storage pricing (regional Standard storage, us-east1), verified 2026-04-09",
        )

    def artifact_registry_gib_month(self, region: str) -> RateQuote:
        return RateQuote(
            ARTIFACT_REGISTRY_GIB_MONTH,
            "gib_month",
            self.source_name,
            "Static pricebook: Artifact Registry pricing (storage), verified 2026-04-09",
        )

    def artifact_registry_free_gib(self) -> Decimal:
        return ARTIFACT_REGISTRY_FREE_GIB

    def cloudsql_cpu_hour(self, region: str, edition: str) -> RateQuote:
        return RateQuote(
            CLOUD_SQL_CPU_HOUR,
            "hour",
            self.source_name,
            "Static pricebook: Cloud SQL pricing (Enterprise CPU, us-east1), verified 2026-04-09",
        )

    def cloudsql_memory_gib_hour(self, region: str, edition: str) -> RateQuote:
        return RateQuote(
            CLOUD_SQL_MEMORY_GIB_HOUR,
            "gib_hour",
            self.source_name,
            "Static pricebook: Cloud SQL pricing (Enterprise memory, us-east1), verified 2026-04-09",
        )

    def cloudsql_storage_gib_hour(self, region: str) -> RateQuote:
        return RateQuote(
            CLOUD_SQL_SSD_GIB_HOUR,
            "gib_hour",
            self.source_name,
            "Static pricebook: Cloud SQL pricing (SSD storage, us-east1), verified 2026-04-09",
        )

    def cloudsql_legacy_bundle_hour(self, region: str) -> RateQuote:
        return RateQuote(
            CLOUD_SQL_ENTERPRISE_BUNDLE_VCPU_HOUR,
            "hour",
            self.source_name,
            "Static pricebook legacy Cloud SQL bundle estimate, verified 2026-04-09",
        )

    def memorystore_basic_gib_hour(self, region: str) -> RateQuote:
        return RateQuote(
            MEMORYSTORE_BASIC_GIB_HOUR,
            "gib_hour",
            self.source_name,
            "Static pricebook: Memorystore for Redis pricing (Basic, us-east1), verified 2026-04-09",
        )

    def cloud_run_request_active_vcpu_hour(self, region: str) -> RateQuote:
        return RateQuote(
            CLOUD_RUN_REQUEST_ACTIVE_VCPU_HOUR,
            "hour",
            self.source_name,
            "Static pricebook: Cloud Run pricing (Services CPU, request-based billing), verified 2026-04-09",
        )

    def cloud_run_request_idle_vcpu_hour(self, region: str) -> RateQuote:
        return RateQuote(
            CLOUD_RUN_REQUEST_IDLE_VCPU_HOUR,
            "hour",
            self.source_name,
            "Static pricebook: Cloud Run pricing (Services CPU idle min instances), verified 2026-04-09",
        )

    def cloud_run_request_memory_gib_hour(self, region: str) -> RateQuote:
        return RateQuote(
            CLOUD_RUN_REQUEST_MEMORY_GIB_HOUR,
            "gib_hour",
            self.source_name,
            "Static pricebook: Cloud Run pricing (Services Memory, request-based billing), verified 2026-04-09",
        )

    def cloud_run_job_vcpu_hour(self, region: str) -> RateQuote:
        return RateQuote(
            CLOUD_RUN_JOB_VCPU_HOUR,
            "hour",
            self.source_name,
            "Static pricebook: Cloud Run pricing (Jobs CPU), verified 2026-04-09",
        )

    def cloud_run_job_memory_gib_hour(self, region: str) -> RateQuote:
        return RateQuote(
            CLOUD_RUN_JOB_MEMORY_GIB_HOUR,
            "gib_hour",
            self.source_name,
            "Static pricebook: Cloud Run pricing (Jobs Memory), verified 2026-04-09",
        )

    def cloud_run_worker_pool_vcpu_hour(self, region: str) -> RateQuote:
        return RateQuote(
            CLOUD_RUN_WORKER_POOL_VCPU_HOUR,
            "hour",
            self.source_name,
            "Static pricebook: Cloud Run pricing (Worker Pools CPU), verified 2026-04-09",
        )

    def cloud_run_worker_pool_memory_gib_hour(self, region: str) -> RateQuote:
        return RateQuote(
            CLOUD_RUN_WORKER_POOL_MEMORY_GIB_HOUR,
            "gib_hour",
            self.source_name,
            "Static pricebook: Cloud Run pricing (Worker Pools Memory), verified 2026-04-09",
        )

    def secret_manager_active_version_month(self) -> RateQuote:
        return RateQuote(
            SECRET_MANAGER_ACTIVE_VERSION_MONTH,
            "month",
            self.source_name,
            "Static pricebook: Secret Manager pricing (active secret versions), verified 2026-04-09",
        )

    def global_forwarding_rule_bundle_hour(self) -> RateQuote:
        return RateQuote(
            GLOBAL_FORWARDING_RULE_BUNDLE_HOUR,
            "hour",
            self.source_name,
            "Static pricebook: Cloud Load Balancing pricing (first 5 global forwarding rules bundle), verified 2026-04-09",
        )

    def cloud_nat_vm_hour(self) -> RateQuote:
        return RateQuote(
            CLOUD_NAT_VM_HOUR,
            "hour",
            self.source_name,
            "Static pricebook: Cloud NAT pricing (per attached VM-hour), verified 2026-04-09",
        )

    def cloud_nat_ip_hour(self) -> RateQuote:
        return RateQuote(
            CLOUD_NAT_IP_HOUR,
            "hour",
            self.source_name,
            "Static pricebook: Cloud NAT pricing (per external IP-hour), verified 2026-04-09",
        )

    def compute_e2_medium_hour(self, region: str) -> RateQuote:
        return RateQuote(
            E2_MEDIUM_HOUR,
            "hour",
            self.source_name,
            "Static pricebook: Compute Engine pricing (e2-medium, us-east1), verified 2026-04-09",
        )

    def compute_e2_custom_vcpu_hour(self, region: str) -> RateQuote:
        return RateQuote(
            E2_CUSTOM_VCPU_HOUR,
            "hour",
            self.source_name,
            "Static pricebook: Compute Engine pricing (E2 custom vCPU, us-east1), verified 2026-04-09",
        )

    def compute_e2_custom_memory_gib_hour(self, region: str) -> RateQuote:
        return RateQuote(
            E2_CUSTOM_MEMORY_GIB_HOUR,
            "gib_hour",
            self.source_name,
            "Static pricebook: Compute Engine pricing (E2 custom memory, us-east1), verified 2026-04-09",
        )

    def pd_balanced_gib_month(self, region: str) -> RateQuote:
        return RateQuote(
            PD_BALANCED_GIB_MONTH,
            "gib_month",
            self.source_name,
            "Static pricebook: Compute Engine disk pricing (pd-balanced, us-east1), verified 2026-04-09",
        )


class PricingApiClient:
    """Minimal Cloud Billing Catalog API client with gcloud-based auth."""

    _shared_env: dict[str, str] | None = None
    _shared_tmp_dir: str | None = None

    def __init__(self, api_key: str | None = None):
        self.api_key = api_key or os.environ.get("GCP_PRICING_API_KEY", "").strip() or None
        self._services: list[dict[str, Any]] | None = None
        self._sku_cache: dict[str, list[dict[str, Any]]] = {}
        self._access_token: str | None = None

    @classmethod
    def _build_shared_env(cls) -> dict[str, str]:
        if cls._shared_env is not None:
            return cls._shared_env

        env = os.environ.copy()
        existing_config = PathLike.home_config()
        if existing_config.exists():
            tmp_target = tempfile.mkdtemp(prefix="gcp-cost-pricing-config-")
            shutil.copytree(existing_config, Path(tmp_target) / "gcloud", dirs_exist_ok=True)
            env["CLOUDSDK_CONFIG"] = str(Path(tmp_target) / "gcloud")
            cls._shared_tmp_dir = tmp_target
            atexit.register(lambda: shutil.rmtree(tmp_target, ignore_errors=True))

        cls._shared_env = env
        return env

    def _get_access_token(self) -> str:
        if self._access_token:
            return self._access_token
        if self.api_key:
            return ""
        result = subprocess.run(
            ["gcloud", "auth", "print-access-token"],
            cwd=REPO_ROOT,
            check=True,
            capture_output=True,
            text=True,
            env=self._build_shared_env(),
        )
        token = result.stdout.strip()
        if not token:
            raise PricingError("Unable to acquire access token for Pricing API. Run gcloud auth login or provide --pricing-api-key.")
        self._access_token = token
        return token

    def _request_json(self, path: str, params: dict[str, str]) -> dict[str, Any]:
        query = dict(params)
        if self.api_key:
            query["key"] = self.api_key
        url = f"https://cloudbilling.googleapis.com{path}?{urllib.parse.urlencode(query)}"
        headers = {"Accept": "application/json"}
        token = self._get_access_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8"))

    def list_services(self) -> list[dict[str, Any]]:
        if self._services is not None:
            return self._services
        services: list[dict[str, Any]] = []
        page_token = ""
        while True:
            payload = self._request_json(
                "/v1/services",
                {"pageSize": "5000", **({"pageToken": page_token} if page_token else {})},
            )
            services.extend(payload.get("services", []))
            page_token = payload.get("nextPageToken", "")
            if not page_token:
                break
        self._services = services
        return services

    def resolve_service(self, display_names: list[str]) -> dict[str, Any]:
        services = self.list_services()
        lowered = [name.lower() for name in display_names]
        for service in services:
            display_name = str(service.get("displayName", "")).lower()
            if display_name in lowered:
                return service
        for service in services:
            display_name = str(service.get("displayName", "")).lower()
            if any(name in display_name for name in lowered):
                return service
        raise PricingError(f"Unable to resolve Pricing API service for candidates: {display_names}")

    def list_skus(self, service_name: str) -> list[dict[str, Any]]:
        if service_name in self._sku_cache:
            return self._sku_cache[service_name]

        skus: list[dict[str, Any]] = []
        page_token = ""
        while True:
            payload = self._request_json(
                f"/v1/{service_name}/skus",
                {"pageSize": "5000", **({"pageToken": page_token} if page_token else {})},
            )
            skus.extend(payload.get("skus", []))
            page_token = payload.get("nextPageToken", "")
            if not page_token:
                break
        self._sku_cache[service_name] = skus
        return skus


class PathLike:
    """Tiny helper to avoid importing pathlib in hot path comments above."""

    @staticmethod
    def home_config():
        env_value = os.environ.get("CLOUDSDK_CONFIG")
        if env_value:
            return Path(env_value).expanduser()
        return (Path.home() / ".config" / "gcloud").expanduser()


class ApiPricingProvider:
    """Live pricing provider backed by Google Cloud Billing Catalog API."""

    source_name = "api"

    def __init__(self, api_key: str | None = None):
        self.client = PricingApiClient(api_key=api_key)
        self._quotes: dict[tuple[str, str], RateQuote] = {}

    def _quote_from_sku(
        self,
        *,
        service_candidates: list[str],
        region: str,
        include_any: list[tuple[str, ...]],
        exclude: tuple[str, ...] = (),
        target_unit: str,
    ) -> RateQuote:
        cache_key = ("|".join(service_candidates) + "|" + region, "|".join(" ".join(item) for item in include_any))
        if cache_key in self._quotes:
            return self._quotes[cache_key]

        service = self.client.resolve_service(service_candidates)
        skus = self.client.list_skus(service["name"])
        matches: list[tuple[int, dict[str, Any], str]] = []
        for sku in skus:
            text = " ".join(
                filter(
                    None,
                    [
                        str(sku.get("description", "")),
                        str(sku.get("displayName", "")),
                        str(sku.get("category", {}).get("resourceGroup", "")),
                        str(sku.get("category", {}).get("resourceFamily", "")),
                    ],
                )
            ).lower()
            if exclude and any(fragment in text for fragment in exclude):
                continue
            service_regions = [str(item).lower() for item in sku.get("serviceRegions", [])]
            region_score = 1
            if service_regions:
                if region.lower() in service_regions:
                    region_score = 3
                elif "global" in service_regions:
                    region_score = 2
                else:
                    continue
            for keywords in include_any:
                if all(keyword.lower() in text for keyword in keywords):
                    matches.append((region_score + len(keywords), sku, text))
                    break

        if not matches:
            raise PricingError(
                f"Unable to resolve Pricing API SKU for service candidates {service_candidates}, region {region}, keywords {include_any}"
            )

        matches.sort(key=lambda item: item[0], reverse=True)
        sku = matches[0][1]
        pricing_info = sku.get("pricingInfo", [])
        if not pricing_info:
            raise PricingError(f"SKU {sku.get('name')} has no pricingInfo")
        expression = pricing_info[-1].get("pricingExpression", {})
        tiered_rates = expression.get("tieredRates", [])
        if not tiered_rates:
            raise PricingError(f"SKU {sku.get('name')} has no tieredRates")
        price = money_to_decimal(tiered_rates[0].get("unitPrice", {}))
        display_quantity = parse_decimal(expression.get("displayQuantity", 1), "1")
        usage_unit = str(expression.get("usageUnit") or expression.get("baseUnit") or "")
        effective_rate = price / display_quantity
        converted = convert_usage_rate(effective_rate, usage_unit, target_unit)
        quote = RateQuote(
            converted,
            target_unit,
            self.source_name,
            f"Pricing API SKU {sku.get('name', '')} ({sku.get('description', '')})",
        )
        self._quotes[cache_key] = quote
        return quote

    def cloud_storage_standard_gib_month(self, region: str) -> RateQuote:
        return self._quote_from_sku(
            service_candidates=["Cloud Storage"],
            region=region,
            include_any=[("standard", "storage")],
            exclude=("nearline", "coldline", "archive", "class a", "class b", "operation", "rapid", "cache"),
            target_unit="gib_month",
        )

    def artifact_registry_gib_month(self, region: str) -> RateQuote:
        return self._quote_from_sku(
            service_candidates=["Artifact Registry"],
            region=region,
            include_any=[("storage",)],
            exclude=("data transfer", "vulnerability"),
            target_unit="gib_month",
        )

    def artifact_registry_free_gib(self) -> Decimal:
        return ARTIFACT_REGISTRY_FREE_GIB

    def cloudsql_cpu_hour(self, region: str, edition: str) -> RateQuote:
        edition_tokens = ("enterprise plus",) if "plus" in edition.lower() else ("enterprise",)
        return self._quote_from_sku(
            service_candidates=["Cloud SQL"],
            region=region,
            include_any=[edition_tokens + ("cpu",), edition_tokens + ("core",)],
            exclude=("commit", "cud", "memory", "ram", "storage"),
            target_unit="hour",
        )

    def cloudsql_memory_gib_hour(self, region: str, edition: str) -> RateQuote:
        edition_tokens = ("enterprise plus",) if "plus" in edition.lower() else ("enterprise",)
        return self._quote_from_sku(
            service_candidates=["Cloud SQL"],
            region=region,
            include_any=[edition_tokens + ("memory",), edition_tokens + ("ram",)],
            exclude=("commit", "cud", "cpu", "core", "storage"),
            target_unit="gib_hour",
        )

    def cloudsql_storage_gib_hour(self, region: str) -> RateQuote:
        return self._quote_from_sku(
            service_candidates=["Cloud SQL"],
            region=region,
            include_any=[("ssd", "storage"), ("ssd",)],
            exclude=("backup", "ha", "regional"),
            target_unit="gib_hour",
        )

    def cloudsql_legacy_bundle_hour(self, region: str) -> RateQuote:
        cpu_quote = self.cloudsql_cpu_hour(region, "enterprise")
        memory_quote = self.cloudsql_memory_gib_hour(region, "enterprise")
        return RateQuote(
            cpu_quote.rate + (memory_quote.rate * Decimal("3.75")),
            "hour",
            self.source_name,
            join_references(cpu_quote, memory_quote),
        )

    def memorystore_basic_gib_hour(self, region: str) -> RateQuote:
        return self._quote_from_sku(
            service_candidates=["Memorystore for Redis", "Cloud Memorystore for Redis", "Memorystore"],
            region=region,
            include_any=[("basic",), ("redis", "basic")],
            exclude=("read", "write", "network", "standard", "ha"),
            target_unit="gib_hour",
        )

    def cloud_run_request_active_vcpu_hour(self, region: str) -> RateQuote:
        return self._quote_from_sku(
            service_candidates=["Cloud Run"],
            region=region,
            include_any=[("services", "cpu", "request-based billing"), ("services", "cpu", "request-based")],
            exclude=("tier 2", "instance-based", "job", "worker pools"),
            target_unit="hour",
        )

    def cloud_run_request_idle_vcpu_hour(self, region: str) -> RateQuote:
        return self._quote_from_sku(
            service_candidates=["Cloud Run"],
            region=region,
            include_any=[("idle", "cpu"), ("services", "cpu", "idle"), ("min instance", "cpu")],
            exclude=("tier 2", "instance-based", "job", "worker pools"),
            target_unit="hour",
        )

    def cloud_run_request_memory_gib_hour(self, region: str) -> RateQuote:
        return self._quote_from_sku(
            service_candidates=["Cloud Run"],
            region=region,
            include_any=[("services", "memory", "request-based billing"), ("services", "memory", "request-based")],
            exclude=("tier 2", "instance-based", "job", "worker pools"),
            target_unit="gib_hour",
        )

    def cloud_run_job_vcpu_hour(self, region: str) -> RateQuote:
        return self._quote_from_sku(
            service_candidates=["Cloud Run"],
            region=region,
            include_any=[("jobs", "cpu", region.lower()), ("jobs", "cpu")],
            exclude=("gpu", "tier 2", "worker pools"),
            target_unit="hour",
        )

    def cloud_run_job_memory_gib_hour(self, region: str) -> RateQuote:
        return self._quote_from_sku(
            service_candidates=["Cloud Run"],
            region=region,
            include_any=[("jobs", "memory", region.lower()), ("jobs", "memory")],
            exclude=("gpu", "tier 2", "worker pools"),
            target_unit="gib_hour",
        )

    def cloud_run_worker_pool_vcpu_hour(self, region: str) -> RateQuote:
        return self._quote_from_sku(
            service_candidates=["Cloud Run"],
            region=region,
            include_any=[("worker pools", "cpu", region.lower()), ("worker pools", "cpu")],
            exclude=("gpu", "job", "services"),
            target_unit="hour",
        )

    def cloud_run_worker_pool_memory_gib_hour(self, region: str) -> RateQuote:
        return self._quote_from_sku(
            service_candidates=["Cloud Run"],
            region=region,
            include_any=[("worker pools", "memory", region.lower()), ("worker pools", "memory")],
            exclude=("gpu", "job", "services"),
            target_unit="gib_hour",
        )

    def secret_manager_active_version_month(self) -> RateQuote:
        return self._quote_from_sku(
            service_candidates=["Secret Manager"],
            region="global",
            include_any=[("active", "secret", "version")],
            exclude=("access", "operation", "rotation"),
            target_unit="month",
        )

    def global_forwarding_rule_bundle_hour(self) -> RateQuote:
        return self._quote_from_sku(
            service_candidates=["Cloud Load Balancing"],
            region="global",
            include_any=[("forwarding", "rule")],
            exclude=("regional", "proxy", "data processed", "additional"),
            target_unit="hour",
        )

    def cloud_nat_vm_hour(self) -> RateQuote:
        return self._quote_from_sku(
            service_candidates=["Virtual Private Cloud", "Networking"],
            region="global",
            include_any=[("cloud nat", "gateway", "uptime"), ("nat", "gateway", "uptime")],
            exclude=("data processing", "private nat"),
            target_unit="hour",
        )

    def cloud_nat_ip_hour(self) -> RateQuote:
        return self._quote_from_sku(
            service_candidates=["Virtual Private Cloud", "Networking"],
            region="global",
            include_any=[("cloud nat", "ip", "usage"), ("nat", "ip", "usage")],
            exclude=("data processing", "private nat"),
            target_unit="hour",
        )

    def compute_e2_medium_hour(self, region: str) -> RateQuote:
        return self._quote_from_sku(
            service_candidates=["Compute Engine"],
            region=region,
            include_any=[("e2-medium",), ("e2", "medium")],
            exclude=("spot", "preemptible", "commit"),
            target_unit="hour",
        )

    def compute_e2_custom_vcpu_hour(self, region: str) -> RateQuote:
        return self._quote_from_sku(
            service_candidates=["Compute Engine"],
            region=region,
            include_any=[("custom", "vcpu"), ("e2", "custom", "vcpu")],
            exclude=("spot", "preemptible", "gpu", "memory", "commit"),
            target_unit="hour",
        )

    def compute_e2_custom_memory_gib_hour(self, region: str) -> RateQuote:
        return self._quote_from_sku(
            service_candidates=["Compute Engine"],
            region=region,
            include_any=[("custom", "memory"), ("e2", "custom", "memory")],
            exclude=("spot", "preemptible", "gpu", "vcpu", "commit"),
            target_unit="gib_hour",
        )

    def pd_balanced_gib_month(self, region: str) -> RateQuote:
        return self._quote_from_sku(
            service_candidates=["Compute Engine"],
            region=region,
            include_any=[("balanced pd",), ("pd balanced",)],
            exclude=("regional", "replication", "iops", "throughput"),
            target_unit="gib_month",
        )


def build_pricing_provider(source: str, api_key: str | None = None) -> StaticPricingProvider | ApiPricingProvider:
    """Instantiate the selected pricing provider."""
    normalized = (source or "static").strip().lower()
    if normalized == "static":
        return StaticPricingProvider()
    if normalized == "api":
        return ApiPricingProvider(api_key=api_key)
    raise PricingError(f"Unsupported pricing source: {source}")
