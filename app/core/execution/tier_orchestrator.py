from typing import Dict, Optional, List, Tuple, Any

from app.models.job import Job
from app.core.logging import logger

# ------------------------------------------------------------------------------
# Constants
# ------------------------------------------------------------------------------
BYTES_TO_GB = 1024**3

# RAM expansion factors: ratio of peak in-memory size to compressed on-disk size.
TEXT_VECTOR_FORMATS = {"geojson", "kml", "json", "csv", "gpx", "gml"}
VECTOR_BINARY_FORMATS = {"geoparquet", "shapefile", "gpkg"}
RASTER_EXPANSION = 3.2
VECTOR_EXPANSION = 4.5
BASE_OVERHEAD_GB = 2.0

# Linear Expansion Model Constants
RUN_PYTHON_BASE_SYSTEM_GB = 4.0
RUN_PYTHON_RASTER_MULT = 5.0
RUN_PYTHON_VECTOR_MULT = 10.0

# run_python sizing
RUN_PYTHON_MIN_RAM_GB = 8.0
RUN_PYTHON_TIER_STEPS = [4.0, 8.0, 16.0, 24.0, 32.0, 64.0]


# LLM-owned memory profile buckets — semantic categorisation of operation memory pressure.
# All hints are LLM-owned — no AST inference.
MEMORY_PROFILE_MULTIPLIERS = {
    "light":     1.0,  # tiled/block-window ops, single-band transforms, simple attribute work
    "medium":    2.0,  # 2–4 simultaneous arrays, multi-band composites, zonal stats, moderate joins
    "heavy":     3.5,  # full-raster in-memory arrays, cost-distance, flow routing, focal stats,
                       # connected components, large vector dissolve/overlay
    "very_high": 5.0,  # iterative propagation, watershed pipelines, graph pixel algorithms,
                       # ML inference on rasters, stacking 10+ bands with transforms
}
MEMORY_PROFILE_MIN_RAM_GB = {
    "light": 8.0,
    "medium": 16.0,
    "heavy": 16.0,
    "very_high": 24.0,
}
RUN_PYTHON_UNKNOWN_SIZE_FLOOR_GB   = 16.0 # safe floor when footprint is unknown
RUN_PYTHON_UNKNOWN_SIZE_BONUS_GB   = 2.0  # uncertainty headroom on top of known estimate
RUN_PYTHON_DOWNLOAD_EXPANSION = 6.0  # max expansion (archive worst-case), covers all download types
RUN_PYTHON_DEFAULT_DOWNLOAD_BUMP_GB = 8.0


# Cloud Run vs Batch thresholds
CLOUD_RUN_MAX_RAM_GB = 32.0
BATCH_MAX_RAM_GB = 64.0
BATCH_TRIGGER_RAW_GB = 5.0

# SSD heuristic for two-pass raster writes
# Peak disk = Input + tmp GTiff + final COG coexist during translate ≈ 3.2x raw input size
# Boot disk usable headroom = 80 GB (100 GB boot - 20 GB OS/image)
BATCH_BOOT_DISK_USABLE_GB = 80.0
TWOPASS_DISK_PEAK_MULTIPLIER = 3.2
BATCH_SSD_UNIT_COUNT = 2  # always attach in pairs (GCP N2 constraint)

# Static tier assignments for external data acquisition tools whose output size
# cannot be estimated from input args. OOM escalation handles edge cases.
STATIC_TIER_OVERRIDES: Dict[str, str] = {
    "gadm_boundary_dataset":       "cloudrun_s",
    "nominatim_place_boundary":    "cloudrun_xs",
    "natural_earth_dataset":       "cloudrun_xs",
    "overture_dataset":            "cloudrun_l",
    "worldpop_dataset":            "cloudrun_l",
    "srtm_dem_dataset":            "cloudrun_xl",
    "esa_worldcover_dataset":      "cloudrun_xl",
}

# For remote acquisition tools, workload is dominated by downloaded/remote data
# rather than by any local AssetID footprint (for example an AOI boundary polygon).
# These tools should use their static tier before generic AssetID auto-sizing.
STATIC_TIER_FIRST_TOOLS = set(STATIC_TIER_OVERRIDES.keys())

# T-shirt buckets for all non-run_python tasks.
# (expanded_gb = raw_disk_gb * expansion_factor + BASE_OVERHEAD_GB)
#
#  expanded_gb  |  RAM   |  CPU
#  -------------|--------|-----
#  < 1 GB       |  4 GB  |   2
#  < 4 GB       |  8 GB  |   2
#  < 12 GB      | 16 GB  |   4
#  >= 12 GB     | 32 GB  |   8
TSHIRT_BUCKETS = [
    (1.0,  4.0,  2),
    (4.0,  8.0,  2),
    (12.0, 16.0, 4),
    (20.0, 24.0, 6),
    (float("inf"), 32.0, 8),
]

# ------------------------------------------------------------------------------
# TierOrchestrator
# ------------------------------------------------------------------------------
class TierOrchestrator:
    """Industrial Orchestrator for Dynamic Resource Allocation."""

    @staticmethod
    def _normalize_run_python_download_hints(
        hints: Dict[str, Any],
    ) -> Dict[str, Any]:
        normalized = dict(hints or {})
        downloads_data = bool(normalized.get("downloads_data"))
        download_gb_raw = normalized.get("download_gb")
        download_gb = float(download_gb_raw or 0.0)
        if download_gb > 0:
            downloads_data = True

        normalized["downloads_data"] = downloads_data
        normalized["download_gb"] = download_gb if download_gb > 0 else None
        return normalized

    @staticmethod
    def _run_python_targets(
        *,
        total_pixels: int,
        raster_size_bytes: int,
        vector_size_bytes: int,
        raster_count: int,
        vector_count: int,
        has_unknown_size: bool,
        hints: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, float]:
        """T-shirt tiering for Python execution.

        Memory model:
            raw_ram = BASE (4 GB)
                    + (raster_gb × 5 + vector_gb × 10) × working_multiplier
                    + download_bump_gb
            working_multiplier = memory_profile bucket (1.0 / 2.0 / 3.5 / 5.0)

        All hints are LLM-owned — no AST inference.
        hints keys:
            memory_profile   — "light" | "medium" | "heavy" | "very_high"
            downloads_data
            download_gb
        """
        hints = hints or {}

        # Full unknown: every input missing footprint metadata
        if has_unknown_size and total_pixels == 0 and raster_size_bytes == 0 and vector_size_bytes == 0:
            return {
                "r_target": RUN_PYTHON_UNKNOWN_SIZE_FLOOR_GB,
                "c_target": 4,
                "raw_size_gb": 0.0,
                "asset_class": "unknown",
                "size_known": False,
                "size_band": "unknown",
            }

        # 1. Input Sizes in GB
        raster_gb = raster_size_bytes / BYTES_TO_GB
        vector_gb = vector_size_bytes / BYTES_TO_GB

        # 2. Multipliers based on Hints (Base + Logic Spikes)
        working_multiplier = 1.0  # Base logic already covered by Linear Mults

        # LLM-owned: semantic operation profile
        memory_profile = str(hints.get("memory_profile") or "light").strip().lower()
        profile_mult = MEMORY_PROFILE_MULTIPLIERS.get(memory_profile, 1.0)
        profile_min_ram_gb = MEMORY_PROFILE_MIN_RAM_GB.get(memory_profile, RUN_PYTHON_MIN_RAM_GB)
        working_multiplier = max(working_multiplier, profile_mult)

        # 3. Download hints: explicit size wins; boolean intent falls back to a fixed uplift
        downloads_data = bool(hints.get("downloads_data"))
        raw_download_gb = float(hints.get("download_gb") or 0.0)
        explicit_download_size = raw_download_gb > 0.0
        if explicit_download_size:
            download_bump_gb = raw_download_gb * RUN_PYTHON_DOWNLOAD_EXPANSION
        elif downloads_data:
            download_bump_gb = RUN_PYTHON_DEFAULT_DOWNLOAD_BUMP_GB
        else:
            download_bump_gb = 0.0

        # 4. Linear Expansion Formula: Baseline + (Raster * 5) + (Vector * 10)
        # This covers Input + Intermediate + Output + RAM Expansion + System Overhead.
        raw_ram = (
            RUN_PYTHON_BASE_SYSTEM_GB
            + (raster_gb * RUN_PYTHON_RASTER_MULT + vector_gb * RUN_PYTHON_VECTOR_MULT) * working_multiplier
            + download_bump_gb
        )

        if has_unknown_size:
            # Partial unknown: flat headroom for missing inputs
            raw_ram += RUN_PYTHON_UNKNOWN_SIZE_BONUS_GB

        raw_ram = max(raw_ram, RUN_PYTHON_MIN_RAM_GB, profile_min_ram_gb)
        if has_unknown_size:
            raw_ram = max(raw_ram, RUN_PYTHON_UNKNOWN_SIZE_FLOOR_GB)

        # Snap to the smallest tier that fits
        ram_gb = next((t for t in RUN_PYTHON_TIER_STEPS if t >= raw_ram), RUN_PYTHON_TIER_STEPS[-1])

        # CPU: derived from RAM tier — no separate formula needed
        if ram_gb >= 32.0:
            cpu_target = 8
        elif ram_gb >= 16.0:
            cpu_target = 4
        else:
            cpu_target = 2
        if has_unknown_size:
            cpu_target = max(cpu_target, 4)

        raw_size_gb = (raster_size_bytes + vector_size_bytes) / BYTES_TO_GB
        if raster_count > 0 and vector_count > 0:
            asset_class = "mixed"
        elif raster_count > 0:
            asset_class = "raster"
        else:
            asset_class = "vector_tabular"

        return {
            "r_target": ram_gb,
            "c_target": cpu_target,
            "raw_size_gb": round(raw_size_gb, 4),
            "asset_class": asset_class,
            "size_known": not has_unknown_size,
            "size_band": f"{'unknown_' if has_unknown_size else ''}ram{ram_gb:.0f}gb",
            "working_multiplier": round(working_multiplier, 2),
            "profile_min_ram_gb": profile_min_ram_gb,
            "downloads_data": downloads_data,
            "explicit_download_size": explicit_download_size,
            "download_bump_gb": round(download_bump_gb, 2),
            "hints_applied": bool(hints),
        }

    @staticmethod
    def _select_from_reqs(
        reqs: Dict[str, Any],
        available_jobs: List[Job],
        task_name: str,
    ) -> Optional[Job]:
        job = TierOrchestrator.select_tier(
            reqs["c_target"], reqs["r_target"], available_jobs,
            raw_size_gb=reqs.get("raw_size_gb", 0.0),
            task_name=task_name,
        )
        # For batch jobs that may write large raster outputs, override ssd_count dynamically.
        # asset_class is set by run_python path; absent for T-shirt tools — fall back to
        # raw_size_gb alone since any large raster batch job may need two-pass disk space.
        if job and job.executor == "batch":
            asset_class = reqs.get("asset_class")
            raw_size_gb = reqs.get("raw_size_gb", 0.0)
            is_raster_job = asset_class in ("raster", "mixed") or (asset_class is None and raw_size_gb > 0)
            if is_raster_job:
                computed = TierOrchestrator.ssd_count_for_raster(raw_size_gb)
                if computed != job.ssd_count:
                    logger.info(
                        "Orchestrator: ssd_override | task=%s | raw_size_gb=%.2f | ssd_count=%d",
                        task_name, raw_size_gb, computed,
                    )
                    job.ssd_count = computed
        return job

    @staticmethod
    async def resolve_task_tier(
        task_name: str,
        args: Dict[str, Any],
        available_jobs: List[Job],
        spec: Optional[Any] = None,
        job_id: Optional[int] = None,
        job_name: Optional[str] = None,
        footprint_overrides: Optional[Dict[str, Any]] = None,
    ) -> Optional[Job]:
        """Central logic to resolve the hardware tier for a given task."""
        job_config = None
        footprint_overrides = footprint_overrides or {}

        # 1. Explicit ID or Name Match
        if job_id:
            job_config = next((j for j in available_jobs if j.id == job_id), None)
        elif job_name:
            job_config = next((j for j in available_jobs if j.name.lower() == job_name.lower()), None)

        if job_config:
            return job_config

        # 2. Smart Discovery: download_file probing
        if task_name == "download_file":
            from .url_probe import probe_url
            url = args.get("url", "")
            probe = await probe_url(url)
            size_bytes = probe.effective_size_bytes
            file_format = probe.file_format
            logger.info(
                f"Orchestrator: download_file sizing | url={url[:80]} | "
                f"size={size_bytes/1e6:.1f}MB [{probe.size_source}] | format={file_format or '?'}"
            )
            reqs = TierOrchestrator.calculate_requirements(
                task_name=task_name,
                raw_size_bytes=size_bytes,
                file_format=file_format,
            )
            return TierOrchestrator._select_from_reqs(reqs, available_jobs, task_name)

        # 3. Static tier override for known external acquisition tools.
        # This runs before AssetID auto-sizing because AOI/boundary assets are
        # often tiny selectors and not representative of the remote workload.
        static_tier_name = STATIC_TIER_OVERRIDES.get(task_name)
        if task_name in STATIC_TIER_FIRST_TOOLS and static_tier_name:
            tier = next((j for j in available_jobs if j.name.lower() == static_tier_name), None)
            if tier:
                logger.info(
                    "Orchestrator: static tier override | task=%s | tier=%s",
                    task_name,
                    static_tier_name,
                )
                return tier

        # 4. Smart Discovery: Asset Footprint Auto-Sizing
        sizing_args = list(spec.auto_size_args) if spec else []
        if task_name == "run_python" and "asset_ids" not in sizing_args:
            sizing_args.append("asset_ids")
        if task_name == "run_python":
            hints = dict(args.get("hints") or {})
            if not hints.get("memory_profile"):
                logger.warning(
                    "Orchestrator: run_python memory_profile hint absent — LLM did not set it"
                )
                hints["memory_profile"] = "medium"
            hints = TierOrchestrator._normalize_run_python_download_hints(hints)
            args["hints"] = hints
        else:
            hints = {}
        if sizing_args:
            found_assets, total_size, total_pixels, primary_format, raster_count, vector_count, has_unknown_size, raster_size_bytes, vector_size_bytes = await TierOrchestrator._collect_sizing_footprint(
                args=args,
                sizing_args=sizing_args,
                footprint_overrides=footprint_overrides,
            )

            if found_assets:
                logger.info(f"Orchestrator: Tool '{task_name}' auto_sizing based on {len(found_assets)} assets (Total Size: {total_size/1e6:.1f}MB)")

                if task_name == "run_python" and has_unknown_size and total_size == 0:
                    logger.warning(
                        "Orchestrator: run_python asset footprint unknown for %s asset(s); using has_unknown_size=True sizing (16 GB)",
                        len(found_assets),
                    )
                    reqs = TierOrchestrator.calculate_requirements(
                        task_name=task_name,
                        raw_size_bytes=0,
                        has_unknown_size=True,
                        hints=hints,
                    )
                    return TierOrchestrator._select_from_reqs(reqs, available_jobs, task_name)
                else:
                    reqs = TierOrchestrator.calculate_requirements(
                        task_name=task_name,
                        raw_size_bytes=total_size,
                        pixel_count=total_pixels if total_pixels > 0 else None,
                        file_format=primary_format,
                        raster_count=raster_count,
                        vector_count=vector_count,
                        has_unknown_size=has_unknown_size,
                        raster_size_bytes=raster_size_bytes,
                        vector_size_bytes=vector_size_bytes,
                        total_pixels=total_pixels,
                        hints=hints,
                    )
                    if task_name == "run_python":
                        logger.info(
                            "Orchestrator: run_python tier decision | asset_class=%s | size_known=%s | size_band=%s | raw_size_gb=%.4f | multiplier=%.2f | hints_applied=%s | cpu=%s | ram_gb=%.1f | memory_profile=%s | downloads_data=%s | explicit_download_size=%s | download_bump_gb=%.2f | reasoning=%s",
                            reqs.get("asset_class"),
                            reqs.get("size_known"),
                            reqs.get("size_band"),
                            reqs.get("raw_size_gb", 0.0),
                            reqs.get("working_multiplier", 2.0),
                            reqs.get("hints_applied", False),
                            reqs["c_target"],
                            reqs["r_target"],
                            hints.get("memory_profile", "unset"),
                            reqs.get("downloads_data", False),
                            reqs.get("explicit_download_size", False),
                            reqs.get("download_bump_gb", 0.0),
                            hints.get("memory_profile_reasoning") or "—",
                        )

                    return TierOrchestrator._select_from_reqs(reqs, available_jobs, task_name)
            else:
                logger.debug(f"Orchestrator: auto_size enabled for '{task_name}' but no referenced assets found in args.")

        # 5. MVP fallback: run_python with no asset footprint still needs a safe floor.
        if task_name == "run_python":
            reqs = TierOrchestrator.calculate_requirements(
                task_name=task_name,
                raw_size_bytes=0,
                has_unknown_size=False,
                hints=hints,
            )

            # Download-driven scripts: RAM is formula-driven via normalized download hints;
            # bump CPU floor to handle expansion work.
            if reqs.get("downloads_data"):
                reqs["c_target"] = max(reqs["c_target"], 4)

            logger.info(
                "Orchestrator: run_python fallback sizing | size_band=no_assets | downloads_data=%s | explicit_download_size=%s | download_bump_gb=%.2f | cpu=%s | ram_gb=%.1f",
                reqs.get("downloads_data", False),
                reqs.get("explicit_download_size", False),
                reqs.get("download_bump_gb", 0.0),
                reqs["c_target"],
                reqs["r_target"],
            )

            return TierOrchestrator._select_from_reqs(reqs, available_jobs, task_name)

        # 6. Static tier override fallback for any remaining tool using this map.
        if static_tier_name:
            tier = next((j for j in available_jobs if j.name.lower() == static_tier_name), None)
            if tier:
                logger.info(
                    "Orchestrator: static tier override | task=%s | tier=%s",
                    task_name,
                    static_tier_name,
                )
                return tier

        # 7. Global Fallback
        return next((j for j in available_jobs if j.name.lower() == "cloudrun_m"), None)

    @staticmethod
    async def _collect_sizing_footprint(
        *,
        args: Dict[str, Any],
        sizing_args: List[str],
        footprint_overrides: Dict[str, Any],
    ) -> Tuple[List[str], int, int, Optional[str], int, int, bool, int, int]:
        """Aggregate sizing footprint across all auto-size asset args.

        Returns:
            (found_assets, total_size, total_pixels, primary_format,
             raster_count, vector_count, has_unknown_size, raster_size_bytes, vector_size_bytes)
        """
        from app.services.assets.service import asset_service

        total_size = 0
        total_pixels = 0
        primary_format = None
        primary_format_size = -1
        found_assets: List[str] = []
        raster_count = 0
        vector_count = 0
        has_unknown_size = False
        raster_size_bytes = 0
        vector_size_bytes = 0

        for arg_name in sizing_args:
            asset_val = args.get(arg_name)
            if not asset_val:
                continue

            asset_ids = asset_val if isinstance(asset_val, (list, tuple, set)) else [asset_val]
            for asset_id in asset_ids:
                found_assets.append(f"{arg_name}={asset_id}")
                footprint = footprint_overrides.get(str(asset_id))
                if not footprint:
                    footprint = await asset_service.get_asset_footprint(str(asset_id))

                size_known = footprint.get("size_known")
                asset_size_raw = footprint.get("size_bytes")
                if size_known is False or asset_size_raw is None:
                    has_unknown_size = True
                    asset_size = 0
                else:
                    asset_size = int(asset_size_raw or 0)
                total_size += asset_size
                pixel_count = int(footprint.get("pixel_count") or 0)
                total_pixels += pixel_count
                file_format = (footprint.get("file_format") or "").lower()

                # Classify: vector formats → vector; raster format OR has pixel_count → raster
                # (empty file_format with pixel_count > 0 means it's a raster with missing format metadata)
                if file_format in TEXT_VECTOR_FORMATS or file_format in VECTOR_BINARY_FORMATS or file_format == "parquet":
                    vector_count += 1
                    vector_size_bytes += asset_size
                elif file_format or pixel_count > 0:
                    raster_count += 1
                    raster_size_bytes += asset_size

                if asset_size > (primary_format_size if primary_format else -1):
                    primary_format = footprint.get("file_format")
                    primary_format_size = asset_size

        return found_assets, total_size, total_pixels, primary_format, raster_count, vector_count, has_unknown_size, raster_size_bytes, vector_size_bytes

    @staticmethod
    def calculate_requirements(
        task_name: str,
        raw_size_bytes: int,
        pixel_count: Optional[int] = None,
        file_format: Optional[str] = None,
        raster_count: Optional[int] = None,
        vector_count: Optional[int] = None,
        has_unknown_size: bool = False,
        raster_size_bytes: int = 0,
        vector_size_bytes: int = 0,
        total_pixels: int = 0,
        hints: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, float]:
        """Calculate CPU and RAM requirements for a task.

        run_python has a dedicated sizing function.
        All other tasks use simple T-shirt bucket sizing:

            expanded_gb = raw_disk_gb × expansion_factor + BASE_OVERHEAD_GB

            expanded_gb  |  RAM   |  CPU
            -------------|--------|-----
            < 1 GB       |  4 GB  |   2
            < 4 GB       |  8 GB  |   2
            < 12 GB      | 16 GB  |   4
            >= 12 GB     | 32 GB  |   8
        """
        if task_name == "run_python":
            return TierOrchestrator._run_python_targets(
                total_pixels=total_pixels or (pixel_count or 0),
                raster_size_bytes=raster_size_bytes,
                vector_size_bytes=vector_size_bytes,
                raster_count=raster_count or 0,
                vector_count=vector_count or 0,
                has_unknown_size=has_unknown_size,
                hints=hints,
            )

        # Expansion factor: how much larger data grows in memory vs. on disk
        fmt = (file_format or "").lower()
        if fmt in TEXT_VECTOR_FORMATS or fmt in VECTOR_BINARY_FORMATS:
            expansion = VECTOR_EXPANSION
        else:
            expansion = RASTER_EXPANSION

        size_raw_gb = raw_size_bytes / BYTES_TO_GB
        expanded_gb = size_raw_gb * expansion + BASE_OVERHEAD_GB

        # T-shirt bucket lookup
        r_target, c_target = next(
            ((ram, cpu) for threshold, ram, cpu in TSHIRT_BUCKETS if expanded_gb < threshold),
            (32.0, 8),  # fallback (should always match the inf bucket, but be safe)
        )

        return {
            "r_target": r_target,
            "c_target": c_target,
            "raw_size_gb": round(size_raw_gb, 4),
        }

    @staticmethod
    def ssd_count_for_raster(raw_size_gb: float) -> int:
        """Return SSD unit count needed for two-pass COG write, or 0 if boot disk is sufficient."""
        peak_disk_gb = raw_size_gb * TWOPASS_DISK_PEAK_MULTIPLIER
        return BATCH_SSD_UNIT_COUNT if peak_disk_gb > BATCH_BOOT_DISK_USABLE_GB else 0

    @staticmethod
    def get_next_tier(current_job: Job, available_jobs: list[Job]) -> Optional[Job]:
        """For OOM escalation: jump to the next sensible higher tier.

        Escalation is lane-aware:
        - From `batch`, only escalate within batch tiers.
        - From `cloud_run`, escalate within cloud_run first; if exhausted, jump to
          a higher-memory batch tier.
        """
        active_jobs = [j for j in available_jobs if j.is_active]
        if not active_jobs:
            return None

        by_mem_then_cpu = lambda j: (j.memory_mib, j.cpu)

        if current_job.executor == "batch":
            batch_jobs = sorted(
                (j for j in active_jobs if j.executor == "batch"),
                key=by_mem_then_cpu,
            )
            return next((j for j in batch_jobs if j.memory_mib > current_job.memory_mib), None)

        if current_job.executor == "cloud_run":
            cloud_jobs = sorted(
                (j for j in active_jobs if j.executor == "cloud_run"),
                key=by_mem_then_cpu,
            )
            next_cloud = next(
                (j for j in cloud_jobs if j.memory_mib > current_job.memory_mib),
                None,
            )
            if next_cloud:
                return next_cloud

            batch_jobs = sorted(
                (j for j in active_jobs if j.executor == "batch"),
                key=by_mem_then_cpu,
            )
            # Cloud Run OOM can be caused by tmpfs/ephemeral storage pressure rather
            # than true RAM exhaustion. First hand off to batch at equal RAM class,
            # then increase RAM only if needed on later retries.
            return next((j for j in batch_jobs if j.memory_mib >= current_job.memory_mib), None)

        # Unknown executor: preserve old behavior as a safe fallback.
        return next(
            (j for j in sorted(active_jobs, key=by_mem_then_cpu) if j.memory_mib > current_job.memory_mib),
            None,
        )

    @staticmethod
    def get_next_tier_for_failure(
        current_job: Job,
        available_jobs: list[Job],
        failure_code: str | None,
    ) -> Optional[Job]:
        """Return the next tier based on failure class.

        DISK_SPACE on Cloud Run should jump directly to Batch because the common
        issue is ephemeral/tmp storage pressure rather than incremental RAM pressure.
        All other failures currently reuse the standard escalation path.
        """
        active_jobs = [j for j in available_jobs if j.is_active]
        if not active_jobs:
            return None

        by_mem_then_cpu = lambda j: (j.memory_mib, j.cpu)

        if failure_code == "DISK_SPACE" and current_job.executor == "cloud_run":
            batch_jobs = sorted(
                (j for j in active_jobs if j.executor == "batch"),
                key=by_mem_then_cpu,
            )
            next_batch = next((j for j in batch_jobs if j.memory_mib >= current_job.memory_mib), None)
            if next_batch:
                logger.warning(
                    "Orchestrator: failure escalation lane switch | failure_code=%s | current_tier=%s | current_executor=%s | next_tier=%s | next_executor=%s",
                    failure_code,
                    current_job.name,
                    current_job.executor,
                    next_batch.name,
                    next_batch.executor,
                )
            return next_batch

        return TierOrchestrator.get_next_tier(current_job, available_jobs)

    @staticmethod
    def select_tier(
        c_target: int,
        r_target: float,
        available_jobs: list[Job],
        raw_size_gb: float = 0.0,
        task_name: Optional[str] = None,
    ) -> Optional[Job]:
        """Find the smallest tier satisfying requirements."""
        if not available_jobs:
            return None

        # All tasks: sort RAM-first — pick the cheapest tier that satisfies both CPU and RAM.
        # CPU-first was a legacy of TASK_INTENSITY; with T-shirt sizing CPU and RAM
        # are co-derived from the same expanded_gb, so the distinction is moot.
        sorted_jobs = sorted(available_jobs, key=lambda j: (j.memory_mib, j.cpu))

        def get_ram_gb(job: Job) -> float:
            return job.memory_mib / 1024.0

        cloud_run_jobs = [j for j in sorted_jobs if j.executor == "cloud_run"]
        batch_jobs = [j for j in sorted_jobs if j.executor == "batch"]

        # Hard cap for MVP. Never provision above 64 GB request target.
        r_target = min(r_target, BATCH_MAX_RAM_GB)

        force_batch = r_target > CLOUD_RUN_MAX_RAM_GB or raw_size_gb >= BATCH_TRIGGER_RAW_GB
        candidate_pool = (batch_jobs if force_batch else cloud_run_jobs) or sorted_jobs

        valid_tiers = [j for j in candidate_pool if j.cpu >= c_target and get_ram_gb(j) >= r_target]

        if not valid_tiers and not force_batch and batch_jobs:
            valid_tiers = [j for j in batch_jobs if j.cpu >= c_target and get_ram_gb(j) >= r_target]

        selected = valid_tiers[0] if valid_tiers else (candidate_pool or sorted_jobs)[-1]
        logger.info(
            "Orchestrator: tier selected | task=%s | requested_cpu=%s | requested_ram_gb=%.1f | raw_size_gb=%.4f | selected_tier=%s | selected_executor=%s | selected_cpu=%s | selected_ram_gb=%.1f | force_batch=%s | exact_fit=%s",
            task_name or "unknown",
            c_target,
            r_target,
            raw_size_gb,
            selected.name,
            selected.executor,
            selected.cpu,
            get_ram_gb(selected),
            force_batch,
            bool(valid_tiers),
        )
        return selected
