"""Helpers for loading deploy configs and generating resource manifests."""

from __future__ import annotations

import csv
import json
import re
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_ENV_ROOT = REPO_ROOT / "deploy" / "env"
DEFAULT_CONFIG_EXAMPLE = REPO_ROOT / "deploy" / "scripts" / "gcp" / "config.env.example"

RUNNER_JOB_TIERS = (
    ("mini-1", "1", "1Gi"),
    ("mini-2", "1", "2Gi"),
    ("light-1", "2", "2Gi"),
    ("light-2", "2", "4Gi"),
    ("light-3", "2", "8Gi"),
    ("medium-1", "4", "4Gi"),
    ("medium-2", "4", "8Gi"),
    ("medium-3", "4", "16Gi"),
    ("strong-1", "6", "8Gi"),
    ("strong-2", "6", "16Gi"),
    ("heavy-1", "8", "8Gi"),
    ("heavy-2", "8", "16Gi"),
    ("heavy-3", "8", "24Gi"),
    ("heavy-4", "8", "32Gi"),
)


@dataclass(slots=True)
class ResourceSpec:
    """Normalized resource manifest row."""

    environment: str
    project_id: str
    resource_kind: str
    resource_name: str
    location: str
    source_script: str
    billing_mode: str
    notes: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_row(self) -> dict[str, str]:
        """Convert the resource spec into a CSV-friendly row."""
        row = asdict(self)
        row["metadata"] = json.dumps(self.metadata, sort_keys=True)
        return {key: str(value) for key, value in row.items()}

    @classmethod
    def from_row(cls, row: dict[str, str]) -> "ResourceSpec":
        """Create a manifest row from CSV data."""
        metadata = row.get("metadata", "").strip()
        return cls(
            environment=row["environment"],
            project_id=row["project_id"],
            resource_kind=row["resource_kind"],
            resource_name=row["resource_name"],
            location=row["location"],
            source_script=row["source_script"],
            billing_mode=row["billing_mode"],
            notes=row.get("notes", ""),
            metadata=json.loads(metadata) if metadata else {},
        )


def resolve_config_selector(selector: str | None) -> Path:
    """Resolve a deploy config selector into an absolute config.env path."""
    if not selector:
        return DEFAULT_CONFIG_EXAMPLE

    candidate = Path(selector).expanduser()
    if candidate.is_file():
        return candidate.resolve()
    if candidate.is_dir() and (candidate / "config.env").is_file():
        return (candidate / "config.env").resolve()

    env_name = selector.lower()
    env_config = DEPLOY_ENV_ROOT / env_name / "config.env"
    if env_config.is_file():
        return env_config.resolve()

    raise FileNotFoundError(f"Unable to resolve config selector: {selector}")


def _extract_assigned_keys(config_path: Path) -> list[str]:
    keys: list[str] = []
    pattern = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=")
    for line in config_path.read_text().splitlines():
        match = pattern.match(line.strip())
        if match:
            keys.append(match.group(1))
    return keys


def load_deploy_config(selector: str | None) -> tuple[Path, dict[str, str]]:
    """Load a deploy config by delegating variable expansion to bash."""
    config_path = resolve_config_selector(selector)
    keys = _extract_assigned_keys(config_path)
    if not keys:
        raise ValueError(f"No shell-style assignments found in {config_path}")

    shell_lines = [
        "set -euo pipefail",
        f"source {json.dumps(str(config_path))}",
        "while IFS= read -r key; do",
        '  printf "%s=%s\\0" "$key" "${!key-}"',
        "done <<'EOF'",
        *keys,
        "EOF",
    ]
    result = subprocess.run(
        ["bash", "-lc", "\n".join(shell_lines)],
        check=True,
        capture_output=True,
        text=False,
        cwd=REPO_ROOT,
    )

    config: dict[str, str] = {}
    for entry in result.stdout.decode("utf-8").split("\0"):
        if not entry:
            continue
        key, _, value = entry.partition("=")
        config[key] = value

    return config_path, config


def is_true(value: str | None) -> bool:
    """Parse shell-style truthy strings."""
    return (value or "").strip().lower() in {"1", "true", "t", "yes", "y", "on"}


def derive_runtime_app_env(config: dict[str, str]) -> str:
    """Map deploy environment labels to canonical app env values."""
    raw_value = (
        config.get("RUNNER_JOB_APP_ENV")
        or config.get("APP_ENV")
        or config.get("ENVIRONMENT")
        or "development"
    ).strip().lower()
    mapping = {
        "dev": "development",
        "development": "development",
        "preprod": "preproduction",
        "preproduction": "preproduction",
        "prod": "production",
        "production": "production",
    }
    return mapping.get(raw_value, raw_value or "development")


def derive_edge_resource_names(config: dict[str, str]) -> dict[str, str]:
    """Mirror deploy/scripts/gcp/_common.sh set_edge_resource_names."""
    app_name = config.get("APP_NAME", "griidai")
    env_name = config.get("ENVIRONMENT", "prod")
    prefix = config.get("RESOURCE_PREFIX") or f"{app_name}-{env_name}"
    return {
        "WEB_EDGE_IP_NAME": config.get("WEB_EDGE_IP_NAME", f"{prefix}-web-edge-ip"),
        "WEB_EDGE_CERT_NAME": config.get("WEB_EDGE_CERT_NAME", f"{prefix}-web-edge-cert"),
        "WEB_EDGE_NEG_NAME": config.get("WEB_EDGE_NEG_NAME", f"{prefix}-web-edge-neg"),
        "WEB_EDGE_BACKEND_NAME": config.get("WEB_EDGE_BACKEND_NAME", f"{prefix}-web-edge-backend"),
        "WEB_EDGE_URL_MAP_NAME": config.get("WEB_EDGE_URL_MAP_NAME", f"{prefix}-web-edge-map"),
        "WEB_EDGE_HTTPS_PROXY_NAME": config.get("WEB_EDGE_HTTPS_PROXY_NAME", f"{prefix}-web-edge-https-proxy"),
        "WEB_EDGE_HTTPS_RULE_NAME": config.get("WEB_EDGE_HTTPS_RULE_NAME", f"{prefix}-web-edge-https-rule"),
        "API_EDGE_IP_NAME": config.get("API_EDGE_IP_NAME", f"{prefix}-api-edge-ip"),
        "API_EDGE_CERT_NAME": config.get("API_EDGE_CERT_NAME", f"{prefix}-api-edge-cert"),
        "API_EDGE_NEG_NAME": config.get("API_EDGE_NEG_NAME", f"{prefix}-api-edge-neg"),
        "API_EDGE_BACKEND_NAME": config.get("API_EDGE_BACKEND_NAME", f"{prefix}-api-edge-backend"),
        "API_EDGE_URL_MAP_NAME": config.get("API_EDGE_URL_MAP_NAME", f"{prefix}-api-edge-map"),
        "API_EDGE_HTTPS_PROXY_NAME": config.get("API_EDGE_HTTPS_PROXY_NAME", f"{prefix}-api-edge-https-proxy"),
        "API_EDGE_HTTPS_RULE_NAME": config.get("API_EDGE_HTTPS_RULE_NAME", f"{prefix}-api-edge-https-rule"),
    }


def should_manage_nat_gateway(config: dict[str, str]) -> bool:
    """Mirror deploy/scripts/gcp/_common.sh should_manage_nat_gateway."""
    worker_runtime = config.get("WORKER_RUNTIME", "worker-pools")
    observability_enabled = is_true(config.get("OBSERVABILITY_ENABLED"))
    use_custom_vpc = is_true(config.get("USE_CUSTOM_VPC", "true"))
    needs_private_vm_egress = worker_runtime == "vm" or observability_enabled
    return use_custom_vpc or needs_private_vm_egress


def _resource(
    config: dict[str, str],
    resource_kind: str,
    resource_name: str,
    location: str,
    source_script: str,
    billing_mode: str,
    notes: str = "",
    **metadata: Any,
) -> ResourceSpec:
    return ResourceSpec(
        environment=config.get("ENVIRONMENT", "unknown"),
        project_id=config["PROJECT_ID"],
        resource_kind=resource_kind,
        resource_name=resource_name,
        location=location,
        source_script=source_script,
        billing_mode=billing_mode,
        notes=notes,
        metadata=metadata,
    )


def generate_resource_manifest(config: dict[str, str]) -> list[ResourceSpec]:
    """Generate a cost-oriented resource manifest from deploy config values."""
    region = config["REGION"]
    zone = config["ZONE"]
    app_env = derive_runtime_app_env(config)
    resources: list[ResourceSpec] = [
        _resource(
            config,
            "cloud_storage_bucket",
            config["DEPLOYMENT_BUCKET_NAME"],
            region,
            "deploy/scripts/gcp/01_bootstrap_gcp.sh",
            "retained-data",
            storage_class=config.get("DEPLOYMENT_BUCKET_STORAGE_CLASS", "STANDARD"),
        ),
        _resource(
            config,
            "artifact_registry_repository",
            config["ARTIFACT_REPO"],
            region,
            "deploy/scripts/gcp/01_bootstrap_gcp.sh",
            "retained-data",
            format="docker",
        ),
        _resource(
            config,
            "cloudsql_instance",
            config["SQL_INSTANCE_NAME"],
            region,
            "deploy/scripts/gcp/01_bootstrap_gcp.sh",
            "fixed",
            edition=config.get("SQL_EDITION", ""),
            cpu=config.get("SQL_CPU", ""),
            memory_mb=config.get("SQL_MEMORY_MB", ""),
            storage_gib=config.get("SQL_STORAGE_SIZE_GB", ""),
        ),
        _resource(
            config,
            "memorystore_instance",
            config["MEMORYSTORE_INSTANCE"],
            region,
            "deploy/scripts/gcp/01_bootstrap_gcp.sh",
            "fixed",
            memory_gib=config.get("MEMORYSTORE_SIZE_GB", ""),
            tier=config.get("MEMORYSTORE_TIER", ""),
        ),
        _resource(
            config,
            "cloud_run_service",
            config["RUN_SERVICE_NAME"],
            region,
            "deploy/scripts/gcp/04_deploy_cloud_run_api.sh",
            "hybrid" if int(config.get("RUN_MIN_INSTANCES", "0")) > 0 else "usage-only",
            cpu=config.get("RUN_CPU", ""),
            memory=config.get("RUN_MEMORY", ""),
            min_instances=config.get("RUN_MIN_INSTANCES", ""),
            max_instances=config.get("RUN_MAX_INSTANCES", ""),
        ),
        _resource(
            config,
            "cloud_run_service",
            config["WEB_SERVICE_NAME"],
            region,
            "deploy/scripts/gcp/08_deploy_frontend_cloud_run.sh",
            "hybrid" if int(config.get("WEB_RUN_MIN_INSTANCES", "0")) > 0 else "usage-only",
            cpu=config.get("WEB_RUN_CPU", ""),
            memory=config.get("WEB_RUN_MEMORY", ""),
            min_instances=config.get("WEB_RUN_MIN_INSTANCES", ""),
            max_instances=config.get("WEB_RUN_MAX_INSTANCES", ""),
        ),
        _resource(
            config,
            "cloud_run_service",
            config["FLOWER_SERVICE_NAME"],
            region,
            "deploy/scripts/gcp/11_deploy_flower_cloud_run.sh",
            "hybrid" if int(config.get("FLOWER_RUN_MIN_INSTANCES", "0")) > 0 else "usage-only",
            cpu=config.get("FLOWER_RUN_CPU", ""),
            memory=config.get("FLOWER_RUN_MEMORY", ""),
            min_instances=config.get("FLOWER_RUN_MIN_INSTANCES", ""),
            max_instances=config.get("FLOWER_RUN_MAX_INSTANCES", ""),
        ),
        _resource(
            config,
            "cloud_run_service",
            config["VECTOR_ORIGIN_SERVICE_NAME"],
            region,
            "deploy/scripts/gcp/12_deploy_vector_tiles_cloud_run.sh",
            "usage-only",
        ),
        _resource(
            config,
            "cloud_run_service",
            config["VECTOR_GATEWAY_SERVICE_NAME"],
            region,
            "deploy/scripts/gcp/12_deploy_vector_tiles_cloud_run.sh",
            "usage-only",
        ),
        _resource(
            config,
            "cloud_run_service",
            config["RASTER_ORIGIN_SERVICE_NAME"],
            region,
            "deploy/scripts/gcp/13_deploy_raster_tiles_cloud_run.sh",
            "usage-only",
        ),
        _resource(
            config,
            "cloud_run_service",
            config["RASTER_GATEWAY_SERVICE_NAME"],
            region,
            "deploy/scripts/gcp/13_deploy_raster_tiles_cloud_run.sh",
            "usage-only",
        ),
    ]

    if config.get("WORKER_RUNTIME", "worker-pools") == "worker-pools":
        resources.extend(
            [
                _resource(
                    config,
                    "cloud_run_worker_pool",
                    config["CELERY_LIGHT_WORKER_POOL_NAME"],
                    region,
                    "deploy/scripts/gcp/05_deploy_workers_worker_pools.sh",
                    "fixed",
                    cpu=config.get("WORKER_POOL_LIGHT_CPU", ""),
                    memory=config.get("WORKER_POOL_LIGHT_MEMORY", ""),
                    instances=config.get("WORKER_POOL_LIGHT_INSTANCES", ""),
                ),
                _resource(
                    config,
                    "cloud_run_worker_pool",
                    config["CELERY_HEAVY_WORKER_POOL_NAME"],
                    region,
                    "deploy/scripts/gcp/05_deploy_workers_worker_pools.sh",
                    "fixed",
                    cpu=config.get("WORKER_POOL_HEAVY_CPU", ""),
                    memory=config.get("WORKER_POOL_HEAVY_MEMORY", ""),
                    instances=config.get("WORKER_POOL_HEAVY_INSTANCES", ""),
                ),
                _resource(
                    config,
                    "cloud_run_worker_pool",
                    config["CELERY_BEAT_WORKER_POOL_NAME"],
                    region,
                    "deploy/scripts/gcp/05_deploy_workers_worker_pools.sh",
                    "fixed",
                    cpu=config.get("WORKER_POOL_BEAT_CPU", ""),
                    memory=config.get("WORKER_POOL_BEAT_MEMORY", ""),
                    instances=config.get("WORKER_POOL_BEAT_INSTANCES", ""),
                ),
            ]
        )
    else:
        resources.append(
            _resource(
                config,
                "compute_instance",
                config["WORKER_VM_NAME"],
                zone,
                "deploy/scripts/gcp/05_deploy_workers_vm.sh",
                "fixed",
                machine_type=config.get("WORKER_MACHINE_TYPE", ""),
                disk_gib=config.get("WORKER_DISK_SIZE_GB", ""),
                disk_type="pd-balanced",
            )
        )

    if is_true(config.get("OBSERVABILITY_ENABLED")):
        resources.append(
            _resource(
                config,
                "compute_instance",
                config["OBSERVABILITY_VM_NAME"],
                zone,
                "deploy/scripts/gcp/16_deploy_observability_vm.sh",
                "fixed",
                machine_type=config.get("OBSERVABILITY_MACHINE_TYPE", ""),
                disk_gib=config.get("OBSERVABILITY_DISK_SIZE_GB", ""),
                disk_type="pd-balanced",
            )
        )

    if should_manage_nat_gateway(config):
        resources.append(
            _resource(
                config,
                "cloud_nat_gateway",
                config["NAT_NAME"],
                region,
                "deploy/scripts/gcp/01_bootstrap_gcp.sh",
                "hybrid",
                router=config.get("NAT_ROUTER_NAME", ""),
                use_custom_vpc=config.get("USE_CUSTOM_VPC", ""),
            )
        )

    if is_true(config.get("GLOBAL_EDGE_ENABLED")):
        edge_names = derive_edge_resource_names(config)
        resources.extend(
            [
                _resource(
                    config,
                    "global_forwarding_rule",
                    edge_names["WEB_EDGE_HTTPS_RULE_NAME"],
                    "global",
                    "deploy/scripts/gcp/15_deploy_global_edge.sh",
                    "fixed",
                    bundle="global_external_application_load_balancer_forwarding_rules",
                    domain=config.get("WEB_EDGE_DOMAIN", ""),
                ),
                _resource(
                    config,
                    "global_forwarding_rule",
                    edge_names["API_EDGE_HTTPS_RULE_NAME"],
                    "global",
                    "deploy/scripts/gcp/15_deploy_global_edge.sh",
                    "fixed",
                    bundle="global_external_application_load_balancer_forwarding_rules",
                    domain=config.get("API_EDGE_DOMAIN", ""),
                ),
            ]
        )

    for secret_name in (
        "APP_ENV_SECRET",
        "WORKER_ENV_SECRET",
        "WEB_BUILD_ENV_SECRET",
        "FLOWER_BASIC_AUTH_SECRET",
        "GCS_SERVICE_ACCOUNT_JSON_SECRET",
        "INTERNAL_TASK_UPDATE_TOKEN_SECRET",
        "VECTOR_API_KEYS_SECRET",
        "VECTOR_BUCKET_SECRET",
        "RASTER_API_KEYS_SECRET",
        "RASTER_BUCKET_SECRET",
        "SQL_DB_PASSWORD_SECRET",
        "PROMETHEUS_METRICS_TOKEN_SECRET",
        "PROMETHEUS_API_CONFIG_SECRET",
        "PROMETHEUS_FLOWER_CONFIG_SECRET",
        "GRAFANA_ADMIN_PASSWORD_SECRET",
    ):
        secret_value = config.get(secret_name, "").strip()
        if not secret_value:
            continue
        if secret_name.startswith("PROMETHEUS_") or secret_name == "GRAFANA_ADMIN_PASSWORD_SECRET":
            if not is_true(config.get("OBSERVABILITY_ENABLED")):
                continue
        resources.append(
            _resource(
                config,
                "secret_manager_secret",
                secret_value,
                "global",
                "deploy/scripts/gcp/01_bootstrap_gcp.sh",
                "retained-data",
                secret_key=secret_name,
            )
        )

    runner_prefix = config.get("RUNNER_JOB_PREFIX", "").strip()
    if runner_prefix:
        for tier_name, cpu, memory in RUNNER_JOB_TIERS:
            resources.append(
                _resource(
                    config,
                    "cloud_run_job_template",
                    f"{runner_prefix}-{tier_name}",
                    region,
                    "deploy/scripts/gcp/17_build_and_deploy_cloud_run_jobs.sh",
                    "usage-only",
                    cpu=cpu,
                    memory=memory,
                    tasks=config.get("RUNNER_JOB_TASKS", "1"),
                    parallelism=config.get("RUNNER_JOB_PARALLELISM", "1"),
                    app_env=app_env,
                )
            )

    return resources


def write_manifest_csv(resources: list[ResourceSpec], output_path: Path) -> None:
    """Persist a resource manifest to CSV."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "environment",
        "project_id",
        "resource_kind",
        "resource_name",
        "location",
        "source_script",
        "billing_mode",
        "notes",
        "metadata",
    ]
    with output_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for resource in resources:
            writer.writerow(resource.to_row())


def read_manifest_csv(manifest_path: Path) -> list[ResourceSpec]:
    """Load a manifest CSV."""
    with manifest_path.open("r", newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        return [ResourceSpec.from_row(row) for row in reader]
