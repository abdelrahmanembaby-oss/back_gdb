#!/usr/bin/env python3
"""Generate a GCP resource manifest and estimate cost from actual deployments."""

from __future__ import annotations

import argparse
import atexit
import csv
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from scripts.gcp_cost.configuration import (
    REPO_ROOT,
    ResourceSpec,
    generate_resource_manifest,
    load_deploy_config,
    read_manifest_csv,
    write_manifest_csv,
)
from scripts.gcp_cost.pricing import PricingError, build_pricing_provider, join_references
from scripts.gcp_cost.pricebook import (
    BYTES_PER_GIB,
    HOURS_PER_MONTH,
    PriceEstimate,
)


def parse_decimal(value: Any, default: str = "0") -> Decimal:
    """Convert a value into Decimal safely."""
    if value in (None, ""):
        return Decimal(default)
    return Decimal(str(value))


def parse_int(value: Any, default: int = 0) -> int:
    """Convert a value into an integer safely."""
    if value in (None, ""):
        return default
    return int(str(value))


def parse_memory_gib(value: Any) -> Decimal:
    """Parse a memory string such as 512Mi or 4Gi into GiB."""
    if value in (None, ""):
        return Decimal("0")

    raw = str(value).strip()
    if raw.endswith("Gi"):
        return parse_decimal(raw[:-2])
    if raw.endswith("G"):
        return parse_decimal(raw[:-1])
    if raw.endswith("Mi"):
        return (parse_decimal(raw[:-2]) / Decimal("1024")).quantize(Decimal("0.000001"))
    if raw.endswith("M"):
        return (parse_decimal(raw[:-1]) / Decimal("1024")).quantize(Decimal("0.000001"))
    return parse_decimal(raw)


def parse_cpu_count(value: Any) -> Decimal:
    """Parse CPU strings from gcloud output."""
    if value in (None, ""):
        return Decimal("0")
    raw = str(value).strip()
    if raw.endswith("m"):
        return (parse_decimal(raw[:-1]) / Decimal("1000")).quantize(Decimal("0.000001"))
    return parse_decimal(raw)


def basename_from_uri(value: str | None) -> str:
    """Extract the final path segment from a GCP selfLink-ish string."""
    if not value:
        return ""
    return value.rstrip("/").split("/")[-1]


def candidate(data: Any, *paths: tuple[Any, ...]) -> Any:
    """Return the first matching nested path from a dict/list structure."""
    for path in paths:
        current = data
        found = True
        for key in path:
            if isinstance(current, list):
                if not isinstance(key, int) or key >= len(current):
                    found = False
                    break
                current = current[key]
            elif isinstance(current, dict):
                if key not in current:
                    found = False
                    break
                current = current[key]
            else:
                found = False
                break
        if found:
            return current
    return None


@dataclass(slots=True)
class ActualResourceState:
    """Normalized state fetched from gcloud."""

    exists: bool
    raw: dict[str, Any] | None
    normalized: dict[str, Any]
    note: str = ""


class GcloudClient:
    """Thin subprocess wrapper around gcloud."""

    _shared_env: dict[str, str] | None = None
    _shared_tmp_dir: str | None = None

    def __init__(self, project_id: str):
        self.project_id = project_id

    @classmethod
    def _build_shared_env(cls) -> dict[str, str]:
        if cls._shared_env is not None:
            return cls._shared_env

        env = os.environ.copy()
        existing_config = Path(env.get("CLOUDSDK_CONFIG", Path.home() / ".config" / "gcloud")).expanduser()
        if existing_config.exists():
            tmp_dir = tempfile.mkdtemp(prefix="gcp-cost-gcloud-")
            tmp_config = Path(tmp_dir) / "gcloud"
            shutil.copytree(existing_config, tmp_config, dirs_exist_ok=True)
            env["CLOUDSDK_CONFIG"] = str(tmp_config)
            cls._shared_tmp_dir = tmp_dir
            atexit.register(lambda: shutil.rmtree(tmp_dir, ignore_errors=True))

        cls._shared_env = env
        return env

    def run(self, args: list[str], text: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["gcloud", *args],
            cwd=REPO_ROOT,
            check=True,
            capture_output=True,
            text=text,
            env=self._build_shared_env(),
        )

    def run_json(self, args: list[str]) -> dict[str, Any]:
        result = self.run([*args, "--format=json"])
        stdout = result.stdout.strip()
        return json.loads(stdout) if stdout else {}

    def try_json(self, args: list[str]) -> ActualResourceState:
        try:
            payload = self.run_json(["--project", self.project_id, *args])
            return ActualResourceState(True, payload, {})
        except subprocess.CalledProcessError as exc:
            note = exc.stderr.strip() or exc.stdout.strip() or "gcloud command failed"
            return ActualResourceState(False, None, {}, note)


def describe_bucket(client: GcloudClient, resource: ResourceSpec) -> ActualResourceState:
    state = client.try_json(["storage", "buckets", "describe", f"gs://{resource.resource_name}"])
    if not state.exists:
        return state

    storage_gib = Decimal("0")
    note = ""
    try:
        usage = client.run(
            ["--project", resource.project_id, "storage", "du", "-s", f"gs://{resource.resource_name}"]
        ).stdout.strip()
        if usage:
            bytes_value = usage.split()[0]
            storage_gib = parse_decimal(bytes_value) / BYTES_PER_GIB
    except subprocess.CalledProcessError as exc:
        note = exc.stderr.strip() or "bucket size lookup failed"

    state.normalized = {
        "storage_class": state.raw.get("storageClass", ""),
        "location": state.raw.get("location", resource.location),
        "storage_gib": storage_gib,
    }
    state.note = note
    return state


def describe_artifact_registry(client: GcloudClient, resource: ResourceSpec) -> ActualResourceState:
    state = client.try_json(
        [
            "artifacts",
            "repositories",
            "describe",
            resource.resource_name,
            "--location",
            resource.location,
        ]
    )
    if not state.exists:
        return state

    storage_gib = Decimal("0")
    note = ""
    try:
        payload = client.run_json(
            [
                "--project",
                resource.project_id,
                "artifacts",
                "files",
                "list",
                "--repository",
                resource.resource_name,
                "--location",
                resource.location,
            ]
        )
        total_bytes = Decimal("0")
        if isinstance(payload, list):
            for item in payload:
                total_bytes += parse_decimal(item.get("sizeBytes", "0"))
        storage_gib = total_bytes / BYTES_PER_GIB
    except subprocess.CalledProcessError as exc:
        note = exc.stderr.strip() or "artifact file size lookup failed"

    state.normalized = {
        "format": state.raw.get("format", ""),
        "storage_gib": storage_gib,
    }
    state.note = note
    return state


def _parse_cloud_sql_tier(tier: str, metadata: dict[str, Any]) -> tuple[Decimal, Decimal]:
    if tier.startswith("db-custom-"):
        parts = tier.split("-")
        if len(parts) >= 4:
            cpu = parse_decimal(parts[2])
            memory_mb = parse_decimal(parts[3])
            return cpu, (memory_mb / Decimal("1024")).quantize(Decimal("0.000001"))
    if tier.startswith("db-perf-optimized-N-"):
        cpu = parse_decimal(tier.split("-")[-1])
        memory_gib = (cpu * Decimal("3840") / Decimal("1024")).quantize(Decimal("0.000001"))
        return cpu, memory_gib

    cpu = parse_decimal(metadata.get("cpu", "0"))
    memory_mb = parse_decimal(metadata.get("memory_mb", "0"))
    return cpu, (memory_mb / Decimal("1024")).quantize(Decimal("0.000001"))


def describe_cloudsql(client: GcloudClient, resource: ResourceSpec) -> ActualResourceState:
    state = client.try_json(["sql", "instances", "describe", resource.resource_name])
    if not state.exists:
        return state

    tier = candidate(state.raw, ("settings", "tier"), ("tier",)) or ""
    cpu, memory_gib = _parse_cloud_sql_tier(str(tier), resource.metadata)
    disk_gib = candidate(state.raw, ("settings", "dataDiskSizeGb"), ("dataDiskSizeGb",), ("currentDiskSize",))
    state.normalized = {
        "edition": candidate(state.raw, ("settings", "edition"), ("edition",)) or resource.metadata.get("edition", ""),
        "tier": tier,
        "cpu": cpu,
        "memory_gib": memory_gib,
        "storage_gib": parse_decimal(disk_gib),
        "region": candidate(state.raw, ("region",)) or resource.location,
    }
    return state


def describe_memorystore(client: GcloudClient, resource: ResourceSpec) -> ActualResourceState:
    state = client.try_json(
        ["redis", "instances", "describe", resource.resource_name, "--region", resource.location]
    )
    if not state.exists:
        return state

    state.normalized = {
        "tier": candidate(state.raw, ("tier",)) or resource.metadata.get("tier", ""),
        "memory_gib": parse_decimal(candidate(state.raw, ("memorySizeGb",)) or resource.metadata.get("memory_gib", "0")),
        "redis_version": candidate(state.raw, ("redisVersion",)),
    }
    return state


def describe_cloud_run_service(client: GcloudClient, resource: ResourceSpec) -> ActualResourceState:
    state = client.try_json(
        ["run", "services", "describe", resource.resource_name, "--region", resource.location]
    )
    if not state.exists:
        return state

    cpu = candidate(
        state.raw,
        ("template", "containers", 0, "resources", "limits", "cpu"),
        ("spec", "template", "spec", "containers", 0, "resources", "limits", "cpu"),
    )
    memory = candidate(
        state.raw,
        ("template", "containers", 0, "resources", "limits", "memory"),
        ("spec", "template", "spec", "containers", 0, "resources", "limits", "memory"),
    )
    min_instances = candidate(
        state.raw,
        ("template", "scaling", "minInstanceCount"),
        ("spec", "template", "metadata", "annotations", "autoscaling.knative.dev/minScale"),
    )
    max_instances = candidate(
        state.raw,
        ("template", "scaling", "maxInstanceCount"),
        ("spec", "template", "metadata", "annotations", "autoscaling.knative.dev/maxScale"),
    )
    state.normalized = {
        "cpu": parse_cpu_count(cpu or resource.metadata.get("cpu", "0")),
        "memory_gib": parse_memory_gib(memory or resource.metadata.get("memory", "0")),
        "min_instances": parse_int(min_instances, parse_int(resource.metadata.get("min_instances", 0))),
        "max_instances": parse_int(max_instances, parse_int(resource.metadata.get("max_instances", 0))),
        "concurrency": parse_int(
            candidate(state.raw, ("template", "maxInstanceRequestConcurrency"), ("spec", "template", "spec", "containerConcurrency")),
            0,
        ),
        "url": candidate(state.raw, ("status", "url")),
    }
    return state


def describe_worker_pool(client: GcloudClient, resource: ResourceSpec) -> ActualResourceState:
    state = client.try_json(
        ["beta", "run", "worker-pools", "describe", resource.resource_name, "--region", resource.location]
    )
    if not state.exists:
        return state

    cpu = candidate(
        state.raw,
        ("spec", "template", "spec", "containers", 0, "resources", "limits", "cpu"),
        ("template", "spec", "containers", 0, "resources", "limits", "cpu"),
    )
    memory = candidate(
        state.raw,
        ("spec", "template", "spec", "containers", 0, "resources", "limits", "memory"),
        ("template", "spec", "containers", 0, "resources", "limits", "memory"),
    )
    instances = candidate(
        state.raw,
        ("spec", "template", "scaling", "manualInstanceCount"),
        ("template", "scaling", "manualInstanceCount"),
        ("scaling", "manualInstanceCount"),
    )
    state.normalized = {
        "cpu": parse_cpu_count(cpu or resource.metadata.get("cpu", "0")),
        "memory_gib": parse_memory_gib(memory or resource.metadata.get("memory", "0")),
        "instances": parse_int(instances, parse_int(resource.metadata.get("instances", 0))),
    }
    return state


def describe_compute_instance(client: GcloudClient, resource: ResourceSpec) -> ActualResourceState:
    state = client.try_json(
        ["compute", "instances", "describe", resource.resource_name, "--zone", resource.location]
    )
    if not state.exists:
        return state

    disks = state.raw.get("disks", []) if isinstance(state.raw, dict) else []
    boot_disk = disks[0] if disks else {}
    state.normalized = {
        "machine_type": basename_from_uri(candidate(state.raw, ("machineType",))) or resource.metadata.get("machine_type", ""),
        "disk_gib": parse_decimal(
            boot_disk.get("diskSizeGb", resource.metadata.get("disk_gib", "0"))
        ),
        "disk_type": basename_from_uri(boot_disk.get("type")) or resource.metadata.get("disk_type", "pd-balanced"),
    }
    return state


def describe_secret(client: GcloudClient, resource: ResourceSpec) -> ActualResourceState:
    state = client.try_json(["secrets", "describe", resource.resource_name])
    if not state.exists:
        return state

    active_versions = 0
    note = ""
    try:
        versions = client.run_json(["--project", resource.project_id, "secrets", "versions", "list", resource.resource_name])
        if isinstance(versions, list):
            active_versions = sum(1 for version in versions if str(version.get("state", "")).upper() == "ENABLED")
    except subprocess.CalledProcessError as exc:
        note = exc.stderr.strip() or "secret versions lookup failed"

    state.normalized = {"active_versions": active_versions}
    state.note = note
    return state


def describe_global_forwarding_rule(client: GcloudClient, resource: ResourceSpec) -> ActualResourceState:
    state = client.try_json(
        ["compute", "forwarding-rules", "describe", resource.resource_name, "--global"]
    )
    if not state.exists:
        return state
    state.normalized = {
        "ip_address": candidate(state.raw, ("IPAddress",), ("IPAddress",)),
        "target": basename_from_uri(candidate(state.raw, ("target",))),
    }
    return state


def describe_cloud_nat(client: GcloudClient, resource: ResourceSpec) -> ActualResourceState:
    router = resource.metadata.get("router", "")
    state = client.try_json(
        [
            "compute",
            "routers",
            "nats",
            "describe",
            resource.resource_name,
            "--router",
            router,
            "--region",
            resource.location,
        ]
    )
    if not state.exists:
        return state
    nat_ips = candidate(state.raw, ("natIps",)) or []
    state.normalized = {
        "nat_ip_count": len(nat_ips) if isinstance(nat_ips, list) else 0,
        "router": router,
    }
    return state


def describe_cloud_run_job(client: GcloudClient, resource: ResourceSpec) -> ActualResourceState:
    state = client.try_json(["run", "jobs", "describe", resource.resource_name, "--region", resource.location])
    if not state.exists:
        return state
    state.normalized = {
        "cpu": parse_cpu_count(resource.metadata.get("cpu", "0")),
        "memory_gib": parse_memory_gib(resource.metadata.get("memory", "0")),
        "tasks": parse_int(resource.metadata.get("tasks", 1), 1),
        "parallelism": parse_int(resource.metadata.get("parallelism", 1), 1),
    }
    return state


def describe_resource(client: GcloudClient, resource: ResourceSpec) -> ActualResourceState:
    """Dispatch gcloud describe commands by resource kind."""
    if resource.resource_kind == "cloud_storage_bucket":
        return describe_bucket(client, resource)
    if resource.resource_kind == "artifact_registry_repository":
        return describe_artifact_registry(client, resource)
    if resource.resource_kind == "cloudsql_instance":
        return describe_cloudsql(client, resource)
    if resource.resource_kind == "memorystore_instance":
        return describe_memorystore(client, resource)
    if resource.resource_kind == "cloud_run_service":
        return describe_cloud_run_service(client, resource)
    if resource.resource_kind == "cloud_run_worker_pool":
        return describe_worker_pool(client, resource)
    if resource.resource_kind == "compute_instance":
        return describe_compute_instance(client, resource)
    if resource.resource_kind == "secret_manager_secret":
        return describe_secret(client, resource)
    if resource.resource_kind == "global_forwarding_rule":
        return describe_global_forwarding_rule(client, resource)
    if resource.resource_kind == "cloud_nat_gateway":
        return describe_cloud_nat(client, resource)
    if resource.resource_kind == "cloud_run_job_template":
        return describe_cloud_run_job(client, resource)
    return ActualResourceState(False, None, {}, f"Unsupported resource kind: {resource.resource_kind}")


def quantize_currency(value: Decimal) -> Decimal:
    """Round to 6 decimal places for stable CSV output."""
    return value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


def make_json_safe(value: Any) -> Any:
    """Recursively convert normalized resource data into JSON-safe values."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(key): make_json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [make_json_safe(item) for item in value]
    if isinstance(value, tuple):
        return [make_json_safe(item) for item in value]
    return value


def estimate_compute_instance(machine_type: str, disk_gib: Decimal, region: str, pricing: Any) -> PriceEstimate:
    """Estimate Compute Engine VM + boot disk cost."""
    machine_type = machine_type.lower()
    if machine_type == "e2-medium":
        compute_quote = pricing.compute_e2_medium_hour(region)
        compute_hourly = compute_quote.rate
        basis = "Compute Engine us-east1 e2-medium + pd-balanced boot disk"
    elif machine_type.startswith("e2-standard-"):
        cpu = parse_decimal(machine_type.split("-")[-1])
        memory_gib = cpu * Decimal("4")
        vcpu_quote = pricing.compute_e2_custom_vcpu_hour(region)
        memory_quote = pricing.compute_e2_custom_memory_gib_hour(region)
        compute_hourly = (cpu * vcpu_quote.rate) + (memory_gib * memory_quote.rate)
        basis = "Approximate E2 standard pricing via us-east1 E2 custom vCPU/memory rates + pd-balanced disk"
    elif machine_type.startswith("e2-"):
        compute_quote = pricing.compute_e2_medium_hour(region)
        compute_hourly = compute_quote.rate
        basis = "Fallback E2 estimate via e2-medium + pd-balanced boot disk"
    else:
        compute_hourly = Decimal("0")
        basis = "No VM rate mapping configured for this machine type; only disk will be priced"

    disk_quote = pricing.pd_balanced_gib_month(region)
    disk_hourly = disk_gib * (disk_quote.rate / HOURS_PER_MONTH)
    hourly = compute_hourly + disk_hourly
    references = []
    if machine_type == "e2-medium":
        references.append(pricing.compute_e2_medium_hour(region))
    elif machine_type.startswith("e2-standard-"):
        references.extend([pricing.compute_e2_custom_vcpu_hour(region), pricing.compute_e2_custom_memory_gib_hour(region)])
    elif machine_type.startswith("e2-"):
        references.append(pricing.compute_e2_medium_hour(region))
    references.append(disk_quote)
    return PriceEstimate(
        hourly,
        hourly,
        basis,
        pricing_source=pricing.source_name,
        pricing_reference=join_references(*references),
    )


def estimate_resource(
    resource: ResourceSpec,
    actual: ActualResourceState,
    bundle_counts: dict[str, int],
    internal_vm_count: int,
    pricing: Any,
) -> PriceEstimate:
    """Convert an actual resource state into a cost estimate."""
    if not actual.exists:
        return PriceEstimate(
            Decimal("0"),
            Decimal("0"),
            "Resource not found",
            actual.note or "Resource not found",
            pricing_source=pricing.source_name,
        )

    if resource.resource_kind == "cloud_storage_bucket":
        storage_gib = parse_decimal(actual.normalized.get("storage_gib", "0"))
        storage_quote = pricing.cloud_storage_standard_gib_month(resource.location)
        hourly = storage_gib * (storage_quote.rate / HOURS_PER_MONTH)
        return PriceEstimate(
            hourly,
            hourly,
            "Cloud Storage Standard retained storage in us-east1",
            actual.note,
            pricing_source=pricing.source_name,
            pricing_reference=storage_quote.reference,
        )

    if resource.resource_kind == "artifact_registry_repository":
        storage_gib = parse_decimal(actual.normalized.get("storage_gib", "0"))
        storage_quote = pricing.artifact_registry_gib_month(resource.location)
        billable_gib = max(storage_gib - pricing.artifact_registry_free_gib(), Decimal("0"))
        hourly = billable_gib * (storage_quote.rate / HOURS_PER_MONTH)
        return PriceEstimate(
            hourly,
            hourly,
            "Artifact Registry retained storage after 0.5 GiB free",
            actual.note,
            pricing_source=pricing.source_name,
            pricing_reference=storage_quote.reference,
        )

    if resource.resource_kind == "cloudsql_instance":
        cpu = parse_decimal(actual.normalized.get("cpu", "0"))
        memory_gib = parse_decimal(actual.normalized.get("memory_gib", "0"))
        storage_gib = parse_decimal(actual.normalized.get("storage_gib", "0"))
        edition = str(actual.normalized.get("edition", "") or resource.metadata.get("edition", "enterprise"))
        cpu_quote = pricing.cloudsql_cpu_hour(resource.location, edition)
        memory_quote = pricing.cloudsql_memory_gib_hour(resource.location, edition)
        storage_quote = pricing.cloudsql_storage_gib_hour(resource.location)
        hourly = (cpu * cpu_quote.rate) + (memory_gib * memory_quote.rate) + (storage_gib * storage_quote.rate)
        return PriceEstimate(
            hourly,
            hourly,
            "Cloud SQL estimate using separate CPU, memory, and SSD storage rates",
            actual.note,
            pricing_source=pricing.source_name,
            pricing_reference=join_references(cpu_quote, memory_quote, storage_quote),
        )

    if resource.resource_kind == "memorystore_instance":
        memory_gib = parse_decimal(actual.normalized.get("memory_gib", "0"))
        memory_quote = pricing.memorystore_basic_gib_hour(resource.location)
        hourly = memory_gib * memory_quote.rate
        return PriceEstimate(
            hourly,
            hourly,
            "Memorystore for Redis Basic retained capacity",
            actual.note,
            pricing_source=pricing.source_name,
            pricing_reference=memory_quote.reference,
        )

    if resource.resource_kind == "cloud_run_service":
        cpu = parse_decimal(actual.normalized.get("cpu", "0"))
        memory_gib = parse_decimal(actual.normalized.get("memory_gib", "0"))
        min_instances = parse_int(actual.normalized.get("min_instances", 0), 0)
        max_instances = max(parse_int(actual.normalized.get("max_instances", 0), 0), min_instances)
        active_cpu_quote = pricing.cloud_run_request_active_vcpu_hour(resource.location)
        idle_cpu_quote = pricing.cloud_run_request_idle_vcpu_hour(resource.location)
        memory_quote = pricing.cloud_run_request_memory_gib_hour(resource.location)
        baseline_hourly = (
            (cpu * idle_cpu_quote.rate) + (memory_gib * memory_quote.rate)
        ) * Decimal(str(min_instances))
        max_hourly = (
            (cpu * active_cpu_quote.rate) + (memory_gib * memory_quote.rate)
        ) * Decimal(str(max(max_instances, 1)))
        return PriceEstimate(
            baseline_hourly,
            max_hourly,
            "Cloud Run request-based billing in us-east1: warm floor from min instances, max capacity from max instances at full active time",
            actual.note,
            pricing_source=pricing.source_name,
            pricing_reference=join_references(active_cpu_quote, idle_cpu_quote, memory_quote),
        )

    if resource.resource_kind == "cloud_run_worker_pool":
        cpu = parse_decimal(actual.normalized.get("cpu", "0"))
        memory_gib = parse_decimal(actual.normalized.get("memory_gib", "0"))
        instances = parse_int(actual.normalized.get("instances", 0), 0)
        cpu_quote = pricing.cloud_run_worker_pool_vcpu_hour(resource.location)
        memory_quote = pricing.cloud_run_worker_pool_memory_gib_hour(resource.location)
        hourly = Decimal(str(instances)) * (
            (cpu * cpu_quote.rate) + (memory_gib * memory_quote.rate)
        )
        return PriceEstimate(
            hourly,
            hourly,
            "Cloud Run worker pool retained instances in us-east1",
            actual.note,
            pricing_source=pricing.source_name,
            pricing_reference=join_references(cpu_quote, memory_quote),
        )

    if resource.resource_kind == "compute_instance":
        machine_type = str(actual.normalized.get("machine_type", ""))
        disk_gib = parse_decimal(actual.normalized.get("disk_gib", "0"))
        estimate = estimate_compute_instance(machine_type, disk_gib, resource.location.rsplit("-", 1)[0], pricing)
        if actual.note:
            estimate.notes = actual.note
        return estimate

    if resource.resource_kind == "secret_manager_secret":
        active_versions = parse_int(actual.normalized.get("active_versions", 0), 0)
        secret_quote = pricing.secret_manager_active_version_month()
        hourly = Decimal(str(active_versions)) * (secret_quote.rate / HOURS_PER_MONTH)
        return PriceEstimate(
            hourly,
            hourly,
            "Secret Manager active-version retention",
            actual.note,
            pricing_source=pricing.source_name,
            pricing_reference=secret_quote.reference,
        )

    if resource.resource_kind == "global_forwarding_rule":
        bundle_name = str(resource.metadata.get("bundle", ""))
        bundle_count = max(bundle_counts.get(bundle_name, 1), 1)
        rule_quote = pricing.global_forwarding_rule_bundle_hour()
        hourly = rule_quote.rate / Decimal(str(bundle_count))
        return PriceEstimate(
            hourly,
            hourly,
            "Global external Application Load Balancer forwarding-rule bundle, distributed evenly across detected rules",
            actual.note,
            pricing_source=pricing.source_name,
            pricing_reference=rule_quote.reference,
        )

    if resource.resource_kind == "cloud_nat_gateway":
        nat_ip_count = parse_int(actual.normalized.get("nat_ip_count", 0), 0)
        vm_quote = pricing.cloud_nat_vm_hour()
        ip_quote = pricing.cloud_nat_ip_hour()
        hourly = (Decimal(str(internal_vm_count)) * vm_quote.rate) + (Decimal(str(nat_ip_count)) * ip_quote.rate)
        return PriceEstimate(
            hourly,
            hourly,
            "Cloud NAT fixed estimate using detected internal VM count plus allocated NAT IPs; excludes processed GiB charges",
            actual.note,
            pricing_source=pricing.source_name,
            pricing_reference=join_references(vm_quote, ip_quote),
        )

    if resource.resource_kind == "cloud_run_job_template":
        cpu = parse_decimal(actual.normalized.get("cpu", "0"))
        memory_gib = parse_decimal(actual.normalized.get("memory_gib", "0"))
        parallelism = max(parse_int(actual.normalized.get("parallelism", 1), 1), 1)
        cpu_quote = pricing.cloud_run_job_vcpu_hour(resource.location)
        memory_quote = pricing.cloud_run_job_memory_gib_hour(resource.location)
        hourly = Decimal(str(parallelism)) * (
            (cpu * cpu_quote.rate) + (memory_gib * memory_quote.rate)
        )
        return PriceEstimate(
            Decimal("0"),
            hourly,
            "Cloud Run jobs incur no retained floor; max capacity assumes the template is executing continuously at configured parallelism",
            actual.note,
            pricing_source=pricing.source_name,
            pricing_reference=join_references(cpu_quote, memory_quote),
        )

    return PriceEstimate(
        Decimal("0"),
        Decimal("0"),
        "Unsupported resource kind",
        actual.note,
        pricing_source=pricing.source_name,
    )


def build_report_rows(resources: list[ResourceSpec], pricing: Any) -> list[dict[str, str]]:
    """Fetch actual configs, estimate costs, and flatten everything into CSV rows."""
    clients: dict[str, GcloudClient] = {}
    actuals: list[tuple[ResourceSpec, ActualResourceState]] = []

    for resource in resources:
        client = clients.setdefault(resource.project_id, GcloudClient(resource.project_id))
        actuals.append((resource, describe_resource(client, resource)))

    bundle_counts: dict[str, int] = {}
    for resource, actual in actuals:
        if actual.exists and resource.resource_kind == "global_forwarding_rule":
            bundle_name = str(resource.metadata.get("bundle", "global_forwarding_rule"))
            bundle_counts[bundle_name] = bundle_counts.get(bundle_name, 0) + 1

    internal_vm_count = sum(
        1
        for resource, actual in actuals
        if actual.exists and resource.resource_kind == "compute_instance"
    )

    rows: list[dict[str, str]] = []
    for resource, actual in actuals:
        estimate = estimate_resource(resource, actual, bundle_counts, internal_vm_count, pricing)
        normalized = actual.normalized
        json_safe_normalized = make_json_safe(normalized)
        rows.append(
            {
                "environment": resource.environment,
                "project_id": resource.project_id,
                "resource_kind": resource.resource_kind,
                "resource_name": resource.resource_name,
                "location": resource.location,
                "source_script": resource.source_script,
                "billing_mode": resource.billing_mode,
                "exists": "yes" if actual.exists else "no",
                "cpu": str(normalized.get("cpu", "")),
                "memory_gib": str(normalized.get("memory_gib", "")),
                "min_instances": str(normalized.get("min_instances", "")),
                "max_instances": str(normalized.get("max_instances", "")),
                "instance_count": str(normalized.get("instances", "")),
                "storage_gib": str(normalized.get("storage_gib", "")),
                "active_versions": str(normalized.get("active_versions", "")),
                "machine_type": str(normalized.get("machine_type", "")),
                "tier": str(normalized.get("tier", "")),
                "edition": str(normalized.get("edition", "")),
                "pricing_source": estimate.pricing_source,
                "pricing_basis": estimate.pricing_basis,
                "pricing_reference": estimate.pricing_reference,
                "hourly_baseline_usd": str(quantize_currency(estimate.hourly_baseline)),
                "monthly_baseline_usd": str(quantize_currency(estimate.monthly_baseline)),
                "hourly_max_capacity_24x7_usd": str(quantize_currency(estimate.hourly_max_capacity)),
                "monthly_max_capacity_24x7_usd": str(quantize_currency(estimate.monthly_max_capacity)),
                "notes": " | ".join(filter(None, [resource.notes, actual.note, estimate.notes])),
                "config_snapshot": json.dumps(json_safe_normalized, sort_keys=True),
            }
        )

    return rows


def write_report_csv(rows: list[dict[str, str]], output_path: Path) -> None:
    """Write the cost report CSV."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "environment",
        "project_id",
        "resource_kind",
        "resource_name",
        "location",
        "source_script",
        "billing_mode",
        "exists",
        "cpu",
        "memory_gib",
        "min_instances",
        "max_instances",
        "instance_count",
        "storage_gib",
        "active_versions",
        "machine_type",
        "tier",
        "edition",
        "pricing_source",
        "pricing_basis",
        "pricing_reference",
        "hourly_baseline_usd",
        "monthly_baseline_usd",
        "hourly_max_capacity_24x7_usd",
        "monthly_max_capacity_24x7_usd",
        "notes",
        "config_snapshot",
    ]
    with output_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def print_summary(rows: list[dict[str, str]]) -> None:
    """Emit a short terminal summary."""
    baseline = sum(parse_decimal(row["monthly_baseline_usd"]) for row in rows)
    max_capacity = sum(parse_decimal(row["monthly_max_capacity_24x7_usd"]) for row in rows)
    present = sum(1 for row in rows if row["exists"] == "yes")
    print(f"Resources analyzed: {len(rows)} total / {present} found")
    print(f"Monthly baseline estimate (USD): {quantize_currency(baseline)}")
    print(f"Monthly max-capacity 24x7 estimate (USD): {quantize_currency(max_capacity)}")


def build_arg_parser() -> argparse.ArgumentParser:
    """Construct the CLI parser."""
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    pricing_source_args = {
        "choices": ("static", "api"),
        "default": "static",
        "help": "Pricing lookup mode: checked-in static pricebook or live Google Pricing API.",
    }

    manifest_parser = subparsers.add_parser("generate-manifest", help="Generate a resource manifest CSV from deploy config.")
    manifest_parser.add_argument("--config", default="preprod", help="Config selector: env name, env dir, or config.env path.")
    manifest_parser.add_argument("--output", required=True, help="Manifest CSV output path.")

    estimate_parser = subparsers.add_parser("estimate", help="Estimate costs from an existing resource manifest CSV.")
    estimate_parser.add_argument("--input", required=True, help="Resource manifest CSV path.")
    estimate_parser.add_argument("--output", required=True, help="Cost report CSV output path.")
    estimate_parser.add_argument("--pricing-source", **pricing_source_args)
    estimate_parser.add_argument("--pricing-api-key", help="Optional API key for public Google Pricing API access.")

    report_parser = subparsers.add_parser("report", help="Generate a manifest from config, then inspect and estimate into CSV.")
    report_parser.add_argument("--config", default="preprod", help="Config selector: env name, env dir, or config.env path.")
    report_parser.add_argument("--output", required=True, help="Cost report CSV output path.")
    report_parser.add_argument("--manifest-output", help="Optional manifest CSV output path.")
    report_parser.add_argument(
        "--resume-manifest",
        action="store_true",
        help="Reuse an existing --manifest-output CSV if present; otherwise generate it once and save it for future runs.",
    )
    report_parser.add_argument("--pricing-source", **pricing_source_args)
    report_parser.add_argument("--pricing-api-key", help="Optional API key for public Google Pricing API access.")

    return parser


def command_generate_manifest(args: argparse.Namespace) -> int:
    config_path, config = load_deploy_config(args.config)
    resources = generate_resource_manifest(config)
    output_path = Path(args.output).resolve()
    write_manifest_csv(resources, output_path)
    print(f"Config loaded from: {config_path}")
    print(f"Manifest rows written: {len(resources)}")
    print(f"Manifest CSV: {output_path}")
    return 0


def command_estimate(args: argparse.Namespace) -> int:
    manifest_path = Path(args.input).resolve()
    resources = read_manifest_csv(manifest_path)
    pricing = build_pricing_provider(args.pricing_source, api_key=args.pricing_api_key)
    rows = build_report_rows(resources, pricing)
    output_path = Path(args.output).resolve()
    write_report_csv(rows, output_path)
    print(f"Manifest CSV: {manifest_path}")
    print(f"Pricing source: {args.pricing_source}")
    print(f"Cost report CSV: {output_path}")
    print_summary(rows)
    return 0


def command_report(args: argparse.Namespace) -> int:
    config_path: Path | None = None
    resources: list[ResourceSpec]

    if args.resume_manifest:
        if not args.manifest_output:
            raise PricingError("--resume-manifest requires --manifest-output so the cached manifest path is known.")
        manifest_output = Path(args.manifest_output).resolve()
        if manifest_output.exists():
            resources = read_manifest_csv(manifest_output)
            print(f"Reusing manifest CSV: {manifest_output}")
        else:
            config_path, config = load_deploy_config(args.config)
            resources = generate_resource_manifest(config)
            write_manifest_csv(resources, manifest_output)
            print(f"Manifest CSV created: {manifest_output}")
    else:
        config_path, config = load_deploy_config(args.config)
        resources = generate_resource_manifest(config)

    pricing = build_pricing_provider(args.pricing_source, api_key=args.pricing_api_key)

    if args.manifest_output and not args.resume_manifest:
        manifest_output = Path(args.manifest_output).resolve()
        write_manifest_csv(resources, manifest_output)
        print(f"Manifest CSV: {manifest_output}")

    rows = build_report_rows(resources, pricing)
    output_path = Path(args.output).resolve()
    write_report_csv(rows, output_path)
    if config_path is not None:
        print(f"Config loaded from: {config_path}")
    print(f"Pricing source: {args.pricing_source}")
    print(f"Cost report CSV: {output_path}")
    print_summary(rows)
    return 0


def main() -> int:
    """CLI entry point."""
    parser = build_arg_parser()
    args = parser.parse_args()
    try:
        if args.command == "generate-manifest":
            return command_generate_manifest(args)
        if args.command == "estimate":
            return command_estimate(args)
        if args.command == "report":
            return command_report(args)
    except PricingError as exc:
        print(f"Pricing error: {exc}")
        return 1
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
