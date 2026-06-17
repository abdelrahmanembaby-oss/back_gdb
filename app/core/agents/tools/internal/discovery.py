"""Discovery and dynamic execution tools exposed to the agent."""

from app.core.agents.tools.base import internal_tool
from app.core.agents.tools.asset_access import resolve_asset
from app.core.logging import logger
from app.services.gis.vector.crs import derive_crs_display_metadata
from app.services.duckdb_service import DuckDBService
from app.sdk import AssetID
from app.sdk import runtime as sdk_runtime
from app.core.execution.contracts import ToolResult
from pathlib import Path
from typing import Literal, Optional
from pydantic import BaseModel, model_validator


class RunPythonHints(BaseModel):
    """Hardware tier sizing hints for run_python. All hints are LLM-owned — no AST inference."""
    memory_profile: Literal["light", "medium", "heavy", "very_high"]
    memory_profile_reasoning: str | None = None
    downloads_data: bool = False
    download_gb: float | None = None

    @model_validator(mode="after")
    def _validate_download_gb(self):
        if self.download_gb is not None and self.download_gb < 0:
            raise ValueError("hints.download_gb must be >= 0")
        if self.download_gb is not None and self.download_gb > 0:
            self.downloads_data = True
        return self




@internal_tool(
    is_background=True,
    display_name="Python Execution",
    failure_hint="Inspect the error, fix the root cause in the code, and retry with a corrected script.",
)
def run_python(code: str, description: str, hints: Optional[RunPythonHints] = None):
    """Execute a Python script as a tracked background job.

    The primary execution path for spatial analysis, raster processing, vector operations,
    and any data task not covered by a dedicated tool.

    Hints:
    - memory_profile is required.
    - Use the lowest bucket that fits the work.
    - If the script downloads data, set downloads_data=True.
    - If the script downloads data, always set download_gb to the best runtime download estimate you can make.

    Resolve asset paths via storage.get_path(asset_alias).
    Return results via ToolResult(message, artifacts, payload).

    Args:
        code: Full Python script. Must end with return ToolResult(...).
        description: One-sentence description of what this script does and why.
        hints: memory_profile is required. Set downloads_data=True when the script
               fetches external data at runtime. If it fetches external data, always
               set download_gb to the best total downloaded-GB estimate you can make.
    """
    from app.sdk import tools
    from app.sdk import runtime as sdk_runtime

    # Wrap the code in a function to match the dynamic tool pattern
    wrapper_name = "custom_ai_script"
    indented_code = "\n".join(f"    {line}" for line in code.splitlines())
    function_wrapped_code = f"def {wrapper_name}():\n{indented_code}"

    try:
        # Use the standard Tool Mesh path for dynamic execution
        result = tools.run_code(
            code=function_wrapped_code,
            function_name=wrapper_name,
            step_name="Processing analysis"
        )

        inner_message = result.message or "Analysis completed"
        inner_status = result.status or "SUCCESS"
        inner_artifacts = result.artifacts or []
        inner_payload = result.payload or {}

        # Detect "soft failures": code returned SUCCESS but describes a failed
        # output branch. Without this, run_python can report success while the
        # task workspace is purged with no published artifacts.
        if inner_status == "SUCCESS" and not inner_artifacts:
            rc = inner_payload.get("return_code")
            failure_like_message = any(
                token in str(inner_message).lower()
                for token in ("fail", "failed", "failure", "error", "empty", "missing")
            )
            if (rc is not None and rc != 0) or failure_like_message:
                inner_status = "FAILURE"
                if inner_message == "Success":
                    inner_message = f"Script returned non-zero exit code: {rc}"

        return ToolResult(
            message=inner_message,
            status=inner_status,
            payload={
                "result": inner_payload,
                "description": description,
            },
            artifacts=inner_artifacts,
        )
    except Exception as e:
        return ToolResult(
            message=f"Python execution failed: {str(e)}",
            status="FAILURE",
            payload={"error": str(e)},
        )


@internal_tool(
    is_background=False,
    display_name="Web Search"
)
def web_search(
    query: str,
    max_results: int = 5,
    search_depth: Literal["basic", "advanced"] = "advanced",
):
    """Search the web. Use when no deterministic tool covers the required data source.

    Args:
        query: Search query string. Be specific — include dataset name, provider, format, and year.
        max_results: Number of results to return (1–10, default 5).
        search_depth: "basic" for fast surface results; "advanced" for deeper crawl (default).

    Returns payload.results — a list of result cards:
        - title:   Page or dataset title.
        - url:     Direct link to the source or download page.
        - snippet: Relevant excerpt from the page content.
        - score:   Relevance score (0–1). Use the highest-scoring result that matches intent.
    """
    from app.core.config import settings
    from langchain_tavily import TavilySearch

    try:
        if not (query or "").strip():
            return ToolResult(message="query is required.", status="FAILURE", payload={})

        if not settings.ai.tavily_api_key:
            return ToolResult(
                message="Web search is not configured (missing TAVILY_API_KEY).",
                status="FAILURE",
                payload={},
            )

        clamped_max_results = max(1, min(int(max_results), 10))
        tavily = TavilySearch(
            max_results=clamped_max_results,
            search_depth=search_depth,
        )
        raw = tavily.invoke({"query": query.strip()}) or {}
        raw_results = raw.get("results") if isinstance(raw, dict) else []
        if not isinstance(raw_results, list):
            raw_results = []

        results = []
        for item in raw_results:
            results.append(
                {
                    "title": item.get("title", ""),
                    "url": item.get("url", ""),
                    "snippet": item.get("content", ""),
                    "score": item.get("score"),
                }
            )

        return ToolResult(
            message=f"Found {len(results)} web results.",
            payload={"query": query.strip(), "results": results},
        )
    except Exception as e:
        return ToolResult(message=f"Web search failed: {str(e)}", status="FAILURE", payload={})


@internal_tool(
    is_background=False,
    display_name="Inspect Metadata",
    failure_hint="Verify the asset exists in the current workspace table and that you are using its asset_alias.",
)
def get_dataset_metadata(asset_ids: list[AssetID]):
    """Get stored metadata for one or more workspace assets.

    Use this to inspect the schema and high-level properties of a dataset before
    planning or execution.

    Common metadata includes:
    - asset kind such as vector or raster
    - whether the asset is derived
    - CRS and spatial extent when available
    - row or feature counts, or raster dimensions, when available
    - vector geometry metadata when available
    - compact column schema and exact column count for non-raster assets (use ``column_count`` for the number of columns — never count from ``schema_compact``; geometry columns are excluded from both and surfaced separately as ``geometry_columns``, primary first)
    - raster band properties: band index, data type (dtype), nodata value,
      color interpretation, and approximate min/max/mean/std per band
      (computed at ingestion via GDAL approxStats — sufficient for planning,
      band mapping, and post-operation validation)

    This tool does not return live sample rows or literal attribute values; use
    ``query_dataset`` for that.

    For raster assets, this tool's band stats are sufficient for nearly all
    workflows. Only use ``get_raster_pixel_statistics`` when the user explicitly
    requests exact pixel-level statistics (e.g. precise mean NDVI, anomaly
    detection over valid pixels).

    Args:
        asset_ids: List of asset aliases for the assets to inspect.

    Returns:
        ToolResult: A result containing a dictionary of metadata for each requested asset.
    """
    results = {}
    session_id = sdk_runtime.get_session_id()
    from app.services.assets.aliases import list_session_asset_alias_rows
    from app.utils.general import run_async
    _alias_rows = run_async(list_session_asset_alias_rows(session_id)) or []
    uuid_to_alias = {row["asset_id"]: row["alias"] for row in _alias_rows}
    for aid in asset_ids:
        asset_obj = resolve_asset(str(aid))

        if asset_obj and asset_obj.metadata is not None:
            meta = dict(asset_obj.metadata or {})
            asset_kind = asset_obj.kind
            if asset_kind and "kind" not in meta:
                meta["kind"] = asset_kind
            crs_raw = meta.get("crs")
            if crs_raw is not None:
                meta.update(derive_crs_display_metadata(crs_raw))
                meta.pop("crs", None)

            # Compact schema into a dense string: "col1 (int64), col2 (string), ..."
            fields = meta.pop("fields", [])
            schema = meta.pop("schema", {}) or {}
            if asset_kind != "raster":
                _geom_cols = set(DuckDBService._detect_geom_cols(schema or fields))
                _primary_geom = DuckDBService._detect_geom_col(schema or fields)
                if _primary_geom:
                    meta["geometry_columns"] = [_primary_geom] + sorted(c for c in _geom_cols if c != _primary_geom)
                elif _geom_cols:
                    meta["geometry_columns"] = sorted(_geom_cols)
                _excluded = {"geometry_bbox"} | _geom_cols | ({_primary_geom} if _primary_geom else set())
                if isinstance(schema, list):
                    _cols = [item for item in schema if item.get("name") not in _excluded]
                    meta["column_count"] = len(_cols)
                    meta["schema_compact"] = ", ".join(f"{item['name']} ({item['type']})" for item in _cols)
                elif isinstance(schema, dict) and schema:
                    _cols = [(k, v) for k, v in schema.items() if k not in _excluded]
                    meta["column_count"] = len(_cols)
                    meta["schema_compact"] = ", ".join(f"{k} ({v})" for k, v in _cols)
                else:
                    _cols = [
                        f for f in fields
                        if (f.get("name") if isinstance(f, dict) else f) not in _excluded
                    ]
                    meta["column_count"] = len(_cols)
                    meta["schema_compact"] = ", ".join(
                        f"{f.get('name')} ({f.get('type')})" if isinstance(f, dict) else f
                        for f in _cols
                    )

            # Drop sample_row if present (do not persist/expose)
            meta.pop("sample_row", None)

            # Raster: merge per-band metadata from the COG file slot if present
            if asset_kind == "raster":
                try:
                    cog_file = asset_obj.get_file(file_format="cog", active_only=False)
                    if cog_file and cog_file.metadata.get("bands"):
                        meta["bands"] = cog_file.metadata["bands"]
                except Exception:
                    pass

            # Prune fields the agent doesn't need
            for key in (
                "capabilities",
                "join_field",
                "asset_role",
                "layer_name",
                "root_asset_id",
                "parent_asset_id",
                "sources",
                "sql_query",
                "view_schema",
                "_original_feature_count",
                "_original_name",
                # CRS display fields — useful for UI/QGIS users, noise for agent
                "crs_display_name",
                "datum_name",
                "crs_method",
                "horizontal_crs_name",
                "horizontal_crs_type",
                "is_compound_crs",
                "vertical_crs_name",
                "celestial_body",
                "reference_frame_type",
            ):
                meta.pop(key, None)

            results[uuid_to_alias.get(str(aid), str(aid))] = meta
        else:
            key = uuid_to_alias.get(str(aid), str(aid))
            results[key] = {"error": "Metadata not found in database"}
    return ToolResult(message=f"Metadata and Schema for {len(asset_ids)} asset(s)", payload=results)

@internal_tool(
    is_background=False,
    display_name="Geocode Location",
    failure_hint="Try rephrasing the query with more specific location details, or use `web_search` to find coordinates and construct the result manually via `run_python`.",
)
def geocode(query: str, mode: str = "forward"):
    """Geocode or reverse geocode using OpenStreetMap Nominatim.

    Args:
        query:
            - If mode='forward', provide a human-readable address (e.g., "New York City").
            - If mode='reverse', provide "lat, lon" (e.g., "40.7128, -74.0060").
        mode: "forward" for address→coordinates, "reverse" for coordinates→address.
    """
    from geopy.geocoders import Nominatim
    from app.core.execution.contracts import ToolResult
    try:
        geolocator = Nominatim(user_agent="griidai_geocoder")
        if mode == "forward":
            loc = geolocator.geocode(query)
            if not loc:
                return ToolResult(message=f"Address '{query}' not found", payload={"found": False})

            return ToolResult(
                message=f"Location found: {loc.latitude}, {loc.longitude}",
                payload={
                    "found": True,
                    "lat": loc.latitude,
                    "lon": loc.longitude,
                    "address": loc.address
                }
            )

        lat, lon = map(float, query.split(","))
        loc = geolocator.reverse((lat, lon))
        if not loc:
            return ToolResult(message=f"No address found for coordinates {query}", payload={"found": False})

        return ToolResult(
            message=f"Address found: {loc.address}",
            payload={
                "found": True,
                "lat": lat,
                "lon": lon,
                "address": loc.address
            }
        )
    except Exception as e:
        raise RuntimeError(f"Geocoding failed: {str(e)}") from e
@internal_tool(
    is_background=True,
    display_name="Compute Raster Stats",
    failure_hint=(
        "Fall back to `get_dataset_metadata` for band stats. "
        "The band statistics there are estimates rather than an exact pixel scan. "
        "If the user explicitly needs exact per-band statistics, use `run_python` to compute exact min/max/mean/std per band ignoring nodata."
    ),
)
def get_raster_pixel_statistics(asset_id: AssetID):
    """Return exact per-band pixel statistics for a raster dataset.

    Computes the following for every band, ignoring nodata pixels:
        - min, max, mean, std  (over valid pixels only)
        - valid_count          (pixels with real data)
        - nodata_count         (masked / fill pixels)
        - total_pixels         (width × height, including nodata)

    Use this tool when the user explicitly needs precise pixel-level statistics.
    Do NOT call this for routine post-operation validation — use ``get_dataset_metadata``
    instead, which reads stored band properties without downloading the file.
    For approximate band info (data type, nodata value, rough range),
    prefer ``get_dataset_metadata`` — it is faster and requires no full scan.

    Args:
        asset_id: Asset alias of the raster asset to analyse.

    Returns:
        ToolResult whose ``payload`` is a dict keyed by band index (as string),
        e.g. ``{"1": {"min": 0.0, "max": 255.0, "mean": 128.4, "std": 42.1,
                      "valid_count": 980000, "nodata_count": 20000,
                      "total_pixels": 1000000}}``.
        Returns status ``"FAILURE"`` if the asset cannot be resolved.
    """
    from osgeo import gdal

    def report(msg, p=None):
        if sdk_runtime.context.is_initialized():
            sdk_runtime.context.report_progress(str(msg), percent=p)

    report("Reading your raster...", 5)

    try:
        asset = resolve_asset(asset_id)
        if not asset:
            return ToolResult(message=f"Asset {asset_id} not found", status="FAILURE")
        full_path = asset.local_path()
    except Exception as e:
        return ToolResult(message=f"Failed to resolve asset path: {str(e)}", status="FAILURE")

    report("Computing statistics...", 20)

    try:
        info = gdal.Info(
            str(full_path),
            format="json",
            stats=True,
            approxStats=False,
        )
        if not info:
            return ToolResult(message="Could not read raster file.", status="FAILURE")
    except Exception as e:
        return ToolResult(message=f"Failed to compute statistics: {str(e)}", status="FAILURE")

    report("Wrapping up...", 95)

    bands = info.get("bands", [])
    total_pixels = info.get("size", [0, 0])
    total_pixels = total_pixels[0] * total_pixels[1]
    results = {}

    for b in bands:
        b_idx = str(b.get("band"))
        b_min = b.get("minimum")
        b_max = b.get("maximum")
        b_mean = b.get("mean")
        b_std = b.get("stdDev")
        valid_percent = float(b.get("metadata", {}).get("", {}).get("STATISTICS_VALID_PERCENT", 100))
        valid_count = round(valid_percent / 100 * total_pixels)
        nodata_count = total_pixels - valid_count
        if b_min is None and b_max is None:
            results[b_idx] = {"error": "No valid data pixels found in band"}
        else:
            results[b_idx] = {
                "min": float(b_min) if b_min is not None else None,
                "max": float(b_max) if b_max is not None else None,
                "mean": float(b_mean) if b_mean is not None else None,
                "std": float(b_std) if b_std is not None else None,
                "valid_count": valid_count,
                "nodata_count": nodata_count,
                "total_pixels": int(total_pixels),
            }

    report("Done.", 100)
    return ToolResult(message=f"Successfully computed statistics for {len(bands)} bands.", payload=results)
