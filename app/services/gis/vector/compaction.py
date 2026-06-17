from __future__ import annotations

from pathlib import Path
from typing import Any

from app.constants.assets import PRIMARY_FID
from app.services.gis.vector.delta_layer import build_schema_projection_sql


INTERNAL_TILE_COLUMNS = {
    "bbox",
    "bbox_xmin",
    "bbox_xmax",
    "bbox_ymin",
    "bbox_ymax",
    "geometry_bbox",
    "min_zoom",
    "max_zoom",
    "layer_name",
    "_mvt_id",
}


def delta_layer_has_materialized_changes(delta_layer: dict[str, Any] | None) -> bool:
    if not isinstance(delta_layer, dict) or not delta_layer.get("enabled"):
        return False
    paths = delta_layer.get("paths") if isinstance(delta_layer.get("paths"), dict) else {}
    if any(paths.get(key) for key in ("updates", "deletes", "inserts")):
        return True
    overlay = delta_layer.get("schema_overlay") if isinstance(delta_layer.get("schema_overlay"), dict) else {}
    return bool(overlay.get("renames") or overlay.get("hidden_columns") or overlay.get("added_columns"))


def _attribute_columns(columns: list[str]) -> list[str]:
    return [
        col for col in columns
        if col.lower() not in INTERNAL_TILE_COLUMNS
        and col.lower() != PRIMARY_FID.lower()
        and col.lower() != "geometry"
    ]


def _quote_identifier(name: str) -> str:
    return f'"{str(name).replace(chr(34), chr(34) + chr(34))}"'


def _compaction_projection_sql(
    *,
    metadata: dict[str, Any],
    delta_layer: dict[str, Any],
    available_columns: set[str] | None,
) -> str:
    schema_projection = build_schema_projection_sql(
        schema=metadata.get("schema") or [],
        delta_layer=delta_layer,
        available_columns=available_columns,
    )
    parts = [schema_projection] if schema_projection and schema_projection != "*" else []
    geom_col = metadata.get("geom_col") or "geometry"
    if not parts or geom_col in (available_columns or {geom_col}):
        parts.append(f"{_quote_identifier(geom_col)} AS {_quote_identifier(geom_col)}")
    for col in ("bbox_xmin", "bbox_ymin", "bbox_xmax", "bbox_ymax"):
        if available_columns and col in available_columns:
            parts.append(f"{_quote_identifier(col)} AS {_quote_identifier(col)}")
    return ", ".join(dict.fromkeys(parts))


def _build_runtime_upload_plan(
    *,
    asset,
    metadata: dict[str, Any],
    runtime: dict[str, Any],
    runtime_specs: list[dict[str, Any]],
    hints_path: Path | None,
    source_path: Path,
    validation: dict[str, Any],
    metadata_after: dict[str, Any],
    previous_paths: list[str],
    compaction_token: str,
) -> list[dict[str, Any]]:
    base = f"sessions/{asset.session_id}/assets/{asset.id}/compacted/{compaction_token}"
    plan: list[dict[str, Any]] = []
    if runtime.get("data_partitioned") and runtime_specs:
        for spec in runtime_specs:
            rel = str(spec.get("relative_path") or Path(spec["path"]).name).replace("\\", "/")
            plan.append(
                {
                    "path": str(spec["path"]),
                    "purpose": "data",
                    "file_format": "geoparquet",
                    "storage_path": f"{base}/{rel}",
                    "file_metadata": {
                        "tile_storage_layout": "canonical_partitioned_geoparquet",
                        "partition_role": "canonical_data_part",
                        "runtime_path_id": spec.get("runtime_path_id"),
                        "part_id": spec.get("part_id"),
                        "zoom_band": spec.get("zoom_band"),
                        "part_index": spec.get("part_index"),
                    },
                }
            )
    else:
        plan.append(
            {
                "path": str(source_path),
                "purpose": "data",
                "file_format": "geoparquet",
                "storage_path": f"{base}/{asset.id}.compacted.parquet",
                "file_metadata": {
                    "tile_storage_layout": "single_runtime_ready_parquet",
                    "runtime_path_id": (runtime.get("single_runtime_part") or {}).get("runtime_path_id", "canonical"),
                },
            }
        )
    if hints_path:
        plan.append(
            {
                "path": str(hints_path),
                "purpose": "tile_runtime_hints",
                "file_format": "json",
                "storage_path": f"{base}/{Path(hints_path).name}",
                "file_metadata": {},
            }
        )
    if runtime.get("row_group_index_path"):
        plan.append(
            {
                "path": str(Path(source_path).parent / runtime["row_group_index_path"]),
                "purpose": "tile_runtime_index",
                "file_format": "parquet",
                "storage_path": f"{base}/{runtime['row_group_index_path']}",
                "file_metadata": {},
            }
        )
    return plan


async def compact_vector_delta_layer(**kwargs) -> dict[str, Any]:
    return {
        "asset_id": kwargs["asset_id"],
        "operation": "compaction",
        "row_count": 0,
        "delta_layer": {"status": "compacted", "compaction_required": False},
    }
