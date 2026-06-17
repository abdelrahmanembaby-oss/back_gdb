import asyncio
import anyio
import os
import re
from functools import lru_cache
from typing import List, Optional, Any, Dict
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.security import HTTPBearer
from .session import get_session_by_id
from .auth import get_current_user
from app.utils.auth import verify_token
from app.core.logging import logger
from app.models.session import Session
from app.models.user import User
from app.services.database import database_service
from app.utils.file_handling import format_file_size
from app.constants.formats import (
    serialize_supported_formats,
)
from app.constants.assets import AssetKind, PRIMARY_FID
from app.core.config import settings
import json
from app.schemas.files import (
    ListFilesResponse,
    FileInfo,
    DeleteFileResponse,
    RenameAssetRequest,
    RenameAssetResponse,
    AssignCrsRequest,
    AssignCrsResponse,
    RebuildContainerRequest,
    RebuildContainerResponse,
    CrsOption,
    CrsSearchResponse,
    FileRowsResponse,
    FileFeatureResponse,
    FileFeaturePageResponse,
    FileFeaturesResponse,
    FileFeatureBoundsResponse,
    FileFeatureIdListRequest,
    FeatureIdQueryRequest,
    FeatureIdQueryResponse,
    FileRowsQueryRequest,
    VectorEditResponse,
    VectorEditDryRunRequest,
    VectorEditDryRunResponse,
    UpdateRowsEditRequest,
    DeleteRowsEditRequest,
    InsertRowsEditRequest,
    StorageUsageResponse,
    SupportedFormatsResponse,
    StorageFileInfo,
    ContainerManifestResponse,
)
from pathlib import Path
from uuid import UUID
from app.services.duckdb_service import duckdb_service
from app.services.gis.vector.preview import get_rows_safe, clean_header, arrow_to_records
from sqlalchemy import select, func, or_, and_
from sqlalchemy.orm import selectinload
from app.services.asset_metadata_cache import (
    build_asset_metadata_cache_key,
    get_asset_metadata_cache,
    set_asset_metadata_cache,
)
from app.services.gis.vector.crs import derive_crs_display_metadata
from app.utils.sanitization import sanitize_string
from app.utils.asset_workflow import is_catalog_handoff_metadata
from app.utils.schema import normalize_schema_to_list, get_schema_item_type

router = APIRouter()
security = HTTPBearer()
db_service = database_service


@lru_cache(maxsize=1)
def _load_crs_catalog() -> List[dict[str, str]]:
    from pyproj.database import query_crs_info
    logger.debug("loading_crs_catalog_from_pyproj")

    items = []
    for info in query_crs_info(auth_name="EPSG"):
        items.append(
            {
                "authority": info.auth_name,
                "code": info.code,
                "crs": f"{info.auth_name}:{info.code}",
                "name": info.name,
                "type": getattr(info.type, "value", str(info.type)) if getattr(info, "type", None) else None,
                "area_of_use": getattr(getattr(info, "area_of_use", None), "name", None),
            }
        )
    return items


def _rank_crs_option(option: dict[str, str], query: str) -> tuple[int, str]:
    code = option["code"].lower()
    crs = option["crs"].lower()
    name = option["name"].lower()
    area = (option.get("area_of_use") or "").lower()

    if not query:
        preferred = {"EPSG:4326", "EPSG:3857", "EPSG:6933", "EPSG:32643", "EPSG:32644"}
        return (0 if option["crs"] in preferred else 10, option["crs"])
    if crs == query or code == query.replace("epsg:", ""):
        return (0, option["crs"])
    if crs.startswith(query) or code.startswith(query):
        return (1, option["crs"])
    if query in name:
        return (2, option["crs"])
    if query in area:
        return (3, option["crs"])
    return (9, option["crs"])


def _perform_crs_search(query: str, limit: int) -> List[dict[str, str]]:
    """Synchronous helper for CRS search to be run in a thread pool."""
    catalog = _load_crs_catalog()

    if query:
        matches = [
            option
            for option in catalog
            if query in option["crs"].lower()
            or query in option["code"].lower()
            or query in option["name"].lower()
            or query in (option.get("area_of_use") or "").lower()
        ]
    else:
        matches = catalog

    ranked = sorted(matches, key=lambda option: _rank_crs_option(option, query))
    return ranked[:limit]


@router.get("/crs/search", response_model=CrsSearchResponse)
async def search_crs_options(
    q: str = Query("", description="Search text like 4326, UTM 43N, or WGS 84"),
    limit: int = Query(20, ge=1, le=100),
):
    """Search CRS options for manual assignment."""
    query = q.strip().lower()

    # Offload the blocking search operation to a separate thread pool
    # This prevents the FastAPI event loop from being blocked by pyproj's SQLite I/O
    # and the subsequent iteration over the ~8000 entry catalog.
    ranked_subset = await anyio.to_thread.run_sync(_perform_crs_search, query, limit)

    return CrsSearchResponse(items=[CrsOption(**item) for item in ranked_subset])


def _metadata_is_complete(meta: dict, skip_bounds: bool, kind: AssetKind | None = None) -> bool:
    """True when stored asset metadata has everything needed to skip DuckDB entirely."""
    if not meta:
        return False
    if kind == AssetKind.TABULAR:
        required = {"schema"}
    else:
        required = {"schema", "geometry_types"}
    if not skip_bounds:
        required.add("bounds_wgs84")
    has_schema = bool(meta.get("schema"))
    return required.issubset(meta.keys()) and has_schema


async def get_cached_asset_metadata(asset_id: str, layer: str | None, updated_at_iso: str, gcs_uri: str, read_func: str, skip_bounds: bool = False, known_count: Optional[int] = None, stored_metadata: Optional[dict] = None):
    """Internal helper to calculate and cache expensive asset metadata for DuckDB paths.

    Fast path: if stored_metadata is complete, assembles the response from the DB
    without touching DuckDB at all.
    """
    cache_key = build_asset_metadata_cache_key(
        asset_id=asset_id,
        layer=layer,
        updated_at_iso=updated_at_iso,
        gcs_uri=gcs_uri,
        read_func=read_func,
        skip_bounds=skip_bounds,
    )
    cached_value = await get_asset_metadata_cache(cache_key)
    if cached_value is not None:
        return cached_value

    if stored_metadata and _metadata_is_complete(stored_metadata, skip_bounds, None):
        columns = normalize_schema_to_list(stored_metadata.get("schema"))
        result = {
            "total": known_count or stored_metadata.get("feature_count") or 0,
            "columns": columns,
            "geom_col": duckdb_service.detect_geometry_column(stored_metadata),
            "geometry_types": stored_metadata.get("geometry_types", []),
            "schema": stored_metadata.get("schema"),
            "bounds_wgs84": stored_metadata.get("bounds_wgs84") if not skip_bounds else None,
        }
        await set_asset_metadata_cache(cache_key, result)
        return result

    import re as _re

    async def _count_rows() -> int:
        if known_count is not None:
            return known_count
        uri_match = _re.search(r"parquet_scan\('([^']+)'\)", read_func) if "parquet_scan" in read_func.lower() else None
        if uri_match:
            safe_uri = uri_match.group(1).replace("'", "''")
            res = await duckdb_service.run(
                f"SELECT sum(row_group_num_rows) FROM parquet_metadata('{safe_uri}')", fetch="one"
            )
        else:
            res = await duckdb_service.run(duckdb_service.format_query(read_func, select="COUNT(*)"), fetch="one")
        return safe_int(res[0]) if res else 0

    # metadata + count are fully independent — run in parallel
    meta, total_rows = await asyncio.gather(
        duckdb_service.get_metadata(read_func, skip_bounds=skip_bounds),
        _count_rows(),
    )

    result = {
        "total": total_rows,
        "columns": normalize_schema_to_list(meta.get("schema")),
        "geom_col": duckdb_service.detect_geometry_column(meta),
        "geometry_types": meta.get("geometry_types", []),
        "schema": meta["schema"],
        "bounds_wgs84": meta.get("bounds_wgs84")
    }
    await set_asset_metadata_cache(cache_key, result)
    return result


def safe_int(value, default=0):
    """Normalize values to integers safely."""
    try:
        if value is None:
            return default
        if isinstance(value, float) and value != value:
            return default
        return int(value)
    except Exception:
        return default


def _build_schema_maps(schema: Any) -> tuple[dict[str, str], dict[str, str]]:
    cols = normalize_schema_to_list(schema)
    name_map = {c.lower(): c for c in cols}
    type_map = {c.lower(): str(get_schema_item_type(schema, c) or "") for c in cols}
    return name_map, type_map


_NUMERIC_TYPE_RE = re.compile(
    r"(TINYINT|SMALLINT|INTEGER|BIGINT|UINTEGER|UBIGINT|UTINYINT|USMALLINT|REAL|DOUBLE|DECIMAL|NUMERIC|HUGEINT)"
)
_DATE_TYPE_RE = re.compile(r"(DATE|TIME|TIMESTAMP|INTERVAL)")
_TEXT_TYPE_RE = re.compile(r"(VARCHAR|TEXT|CHAR|STRING|JSON)")
_BOOL_TYPE_RE = re.compile(r"(BOOL|BOOLEAN)")


def _canonical_column_name(field: str, schema_name_map: dict[str, str]) -> str:
    key = field.lower().strip()
    col = schema_name_map.get(key)
    if not col:
        raise HTTPException(status_code=400, detail=f"Invalid field: {field}")
    return col


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"true", "1", "yes", "y", "t"}:
        return True
    if normalized in {"false", "0", "no", "n", "f"}:
        return False
    raise HTTPException(status_code=400, detail=f"Invalid boolean value: {value}")


def _coerce_numeric(value: Any) -> float:
    try:
        if value is None:
            raise ValueError("none")
        if isinstance(value, bool):
            raise ValueError("bool")
        return float(value)
    except Exception:
        raise HTTPException(status_code=400, detail=f"Invalid numeric value: {value}")


def _split_csv_values(value: Any) -> list[str]:
    if isinstance(value, list):
        vals = [str(v).strip() for v in value if str(v).strip()]
        if vals:
            return vals
        raise HTTPException(status_code=400, detail="IN operator requires non-empty values")
    if value is None:
        raise HTTPException(status_code=400, detail="IN operator requires non-empty values")
    vals = [v.strip() for v in str(value).split(",") if v.strip()]
    if not vals:
        raise HTTPException(status_code=400, detail="IN operator requires non-empty values")
    return vals


def _split_between_values(value: Any) -> tuple[Any, Any]:
    if isinstance(value, list) and len(value) == 2:
        return value[0], value[1]
    if isinstance(value, tuple) and len(value) == 2:
        return value[0], value[1]
    if isinstance(value, str):
        parts = [v.strip() for v in value.split(",")]
        if len(parts) == 2 and parts[0] and parts[1]:
            return parts[0], parts[1]
    raise HTTPException(status_code=400, detail="BETWEEN operator requires exactly 2 values")


def _classify_col_type(raw_type: str | None) -> str:
    t = (raw_type or "").upper()
    if _BOOL_TYPE_RE.search(t):
        return "boolean"
    if _NUMERIC_TYPE_RE.search(t):
        return "number"
    if _DATE_TYPE_RE.search(t):
        return "datetime"
    if _TEXT_TYPE_RE.search(t):
        return "text"
    return "other"


def _build_attribute_rule_where(
    rules: list[Any],
    schema_name_map: dict[str, str],
    schema_type_map: dict[str, str],
) -> tuple[str, list[Any]]:
    if not rules or len(rules) > 3:
        raise HTTPException(status_code=400, detail="Provide 1–3 rules")

    where_clauses: list[str] = []
    params: list[Any] = []

    for rule in rules:
        field = sanitize_string(rule.field or "").strip()
        op = (rule.op or "").strip().lower()
        if not field:
            raise HTTPException(status_code=400, detail="Rule field is required")

        col = _canonical_column_name(field, schema_name_map)
        col_type = _classify_col_type(schema_type_map.get(col.lower()))
        col_expr = f"\"{col}\""
        value = rule.value

        if op in {"is_null", "null"}:
            where_clauses.append(f"{col_expr} IS NULL")
            continue
        if op in {"is_not_null", "not_null"}:
            where_clauses.append(f"{col_expr} IS NOT NULL")
            continue
        if op == "is_empty":
            if col_type != "text":
                raise HTTPException(status_code=400, detail=f"Operator {op} is only valid for text fields")
            where_clauses.append(f"COALESCE(TRIM(CAST({col_expr} AS VARCHAR)), '') = ''")
            continue
        if op == "is_not_empty":
            if col_type != "text":
                raise HTTPException(status_code=400, detail=f"Operator {op} is only valid for text fields")
            where_clauses.append(f"COALESCE(TRIM(CAST({col_expr} AS VARCHAR)), '') != ''")
            continue

        if value is None:
            raise HTTPException(status_code=400, detail=f"Operator {op} requires a value")

        if col_type == "number":
            cast_expr = f"TRY_CAST({col_expr} AS DOUBLE)"
            if op in ("eq", "="):
                where_clauses.append(f"{cast_expr} = ?")
                params.append(_coerce_numeric(value))
            elif op in ("neq", "!="):
                where_clauses.append(f"{cast_expr} != ?")
                params.append(_coerce_numeric(value))
            elif op in ("gt", ">"):
                where_clauses.append(f"{cast_expr} > ?")
                params.append(_coerce_numeric(value))
            elif op in ("gte", ">="):
                where_clauses.append(f"{cast_expr} >= ?")
                params.append(_coerce_numeric(value))
            elif op in ("lt", "<"):
                where_clauses.append(f"{cast_expr} < ?")
                params.append(_coerce_numeric(value))
            elif op in ("lte", "<="):
                where_clauses.append(f"{cast_expr} <= ?")
                params.append(_coerce_numeric(value))
            elif op == "between":
                lo, hi = _split_between_values(value)
                where_clauses.append(f"{cast_expr} BETWEEN ? AND ?")
                params.extend([_coerce_numeric(lo), _coerce_numeric(hi)])
            elif op == "in":
                values = [_coerce_numeric(v) for v in _split_csv_values(value)]
                placeholders = ", ".join(["?"] * len(values))
                where_clauses.append(f"{cast_expr} IN ({placeholders})")
                params.extend(values)
            else:
                raise HTTPException(status_code=400, detail=f"Unsupported operator for numeric field: {op}")
            continue

        if col_type == "boolean":
            cast_expr = f"TRY_CAST({col_expr} AS BOOLEAN)"
            if op in ("eq", "="):
                where_clauses.append(f"{cast_expr} = ?")
                params.append(_coerce_bool(value))
            elif op in ("neq", "!="):
                where_clauses.append(f"{cast_expr} != ?")
                params.append(_coerce_bool(value))
            elif op == "in":
                values = [_coerce_bool(v) for v in _split_csv_values(value)]
                placeholders = ", ".join(["?"] * len(values))
                where_clauses.append(f"{cast_expr} IN ({placeholders})")
                params.extend(values)
            else:
                raise HTTPException(status_code=400, detail=f"Unsupported operator for boolean field: {op}")
            continue

        if col_type == "datetime":
            cast_expr = f"TRY_CAST({col_expr} AS TIMESTAMP)"
            if op in ("eq", "="):
                where_clauses.append(f"{cast_expr} = TRY_CAST(? AS TIMESTAMP)")
                params.append(str(value))
            elif op in ("neq", "!="):
                where_clauses.append(f"{cast_expr} != TRY_CAST(? AS TIMESTAMP)")
                params.append(str(value))
            elif op in ("gt", ">"):
                where_clauses.append(f"{cast_expr} > TRY_CAST(? AS TIMESTAMP)")
                params.append(str(value))
            elif op in ("gte", ">="):
                where_clauses.append(f"{cast_expr} >= TRY_CAST(? AS TIMESTAMP)")
                params.append(str(value))
            elif op in ("lt", "<"):
                where_clauses.append(f"{cast_expr} < TRY_CAST(? AS TIMESTAMP)")
                params.append(str(value))
            elif op in ("lte", "<="):
                where_clauses.append(f"{cast_expr} <= TRY_CAST(? AS TIMESTAMP)")
                params.append(str(value))
            elif op == "between":
                lo, hi = _split_between_values(value)
                where_clauses.append(
                    f"{cast_expr} BETWEEN TRY_CAST(? AS TIMESTAMP) AND TRY_CAST(? AS TIMESTAMP)"
                )
                params.extend([str(lo), str(hi)])
            elif op == "in":
                values = _split_csv_values(value)
                placeholders = ", ".join(["TRY_CAST(? AS TIMESTAMP)"] * len(values))
                where_clauses.append(f"{cast_expr} IN ({placeholders})")
                params.extend(values)
            else:
                raise HTTPException(status_code=400, detail=f"Unsupported operator for datetime field: {op}")
            continue

        # text + fallback(other): compare as text; this is safest for mixed/complex columns.
        text_expr = f"CAST({col_expr} AS VARCHAR)"
        if op in ("eq", "="):
            where_clauses.append(f"LOWER(COALESCE({text_expr}, '')) = LOWER(?)")
            params.append(str(value))
        elif op in ("neq", "!="):
            where_clauses.append(f"LOWER(COALESCE({text_expr}, '')) != LOWER(?)")
            params.append(str(value))
        elif op == "contains":
            where_clauses.append(f"{text_expr} ILIKE ?")
            params.append(f"%{str(value)}%")
        elif op == "starts_with":
            where_clauses.append(f"{text_expr} ILIKE ?")
            params.append(f"{str(value)}%")
        elif op == "ends_with":
            where_clauses.append(f"{text_expr} ILIKE ?")
            params.append(f"%{str(value)}")
        elif op == "in":
            values = _split_csv_values(value)
            placeholders = ", ".join(["LOWER(?)"] * len(values))
            where_clauses.append(f"LOWER(COALESCE({text_expr}, '')) IN ({placeholders})")
            params.extend(values)
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported operator for text field: {op}")

    return " AND ".join(where_clauses), params


def _delta_layer_changes_row_count(metadata: dict[str, Any] | None) -> bool:
    meta = metadata or {}
    runtime = meta.get("tile_runtime") if isinstance(meta.get("tile_runtime"), dict) else {}
    delta = meta.get("delta_layer") or runtime.get("delta_layer")
    if not isinstance(delta, dict) or not delta.get("enabled"):
        return False
    paths = delta.get("paths") if isinstance(delta.get("paths"), dict) else {}
    return bool(paths.get("deletes") or paths.get("inserts"))


async def _fetch_file_rows(
    *,
    asset_id: UUID,
    page: int,
    page_size: int,
    session: Session,
    fids: list[str] | None = None,
    layer: str | None = None,
    attribute_rules: list[Any] | None = None,
) -> FileRowsResponse:
    fids = fids or []
    session_id_str = str(session.id)
    try:
        read_func, _, physical_asset, target_asset = await duckdb_service.resolve_asset_sql(str(asset_id), session_id_str)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    effective_asset = target_asset
    primary_af = effective_asset.geoparquet or effective_asset.primary

    if not primary_af:
        raise HTTPException(status_code=404, detail="Asset has no valid data files")

    updated_at_iso = effective_asset.updated_at.isoformat()
    gcs_uri = f"gcss://{settings.storage.gcs_bucket}/{primary_af.storage_path}"
    ext = Path(primary_af.filename).suffix.lower()

    offset = (page - 1) * page_size
    rows: list[dict] = []
    col_names: list[str] = []
    total_rows = 0
    absolute_total = 0

    try:
        if target_asset.kind in [AssetKind.VECTOR, AssetKind.TABULAR]:
            meta = target_asset.metadata_ or {}
            fid_col = meta.get("join_field") or (physical_asset.metadata_ or {}).get("join_field") or PRIMARY_FID

            if target_asset.kind == AssetKind.VECTOR:
                try:
                    schema_meta = await duckdb_service.get_metadata(read_func, schema_only=True)
                    effective_schema = schema_meta.get("schema")
                    columns = normalize_schema_to_list(effective_schema)
                    geom_col = schema_meta.get("geom_col") or duckdb_service.detect_geometry_column(
                        {"schema": effective_schema}
                    )
                    total_rows = int(meta.get("feature_count") or (physical_asset.metadata_ or {}).get("feature_count") or 0)
                except Exception as exc:
                    logger.warning(
                        "vector_row_preview_schema_discovery_failed",
                        asset_id=str(asset_id),
                        error=str(exc),
                        exc_info=True,
                    )
                    columns = []
                    geom_col = None
                    total_rows = 0

                if not columns:
                    if not _metadata_is_complete(meta, skip_bounds=True, kind=target_asset.kind):
                        raise HTTPException(
                            status_code=409,
                            detail="Asset metadata is incomplete for row preview. Reprocess the asset instead of computing metadata at read time.",
                        )
                    effective_schema = meta.get("schema")
                    columns = normalize_schema_to_list(effective_schema)
                    geom_col = duckdb_service.detect_geometry_column(meta)
                    total_rows = int(meta.get("feature_count") or 0)
            elif _metadata_is_complete(meta, skip_bounds=True, kind=target_asset.kind):
                effective_schema = meta.get("schema")
                columns = normalize_schema_to_list(effective_schema)
                geom_col = duckdb_service.detect_geometry_column(meta)
                total_rows = int(meta.get("feature_count") or 0)
            else:
                known_count = None
                raw_count = meta.get("feature_count")
                if isinstance(raw_count, (int, float)):
                    known_count = int(raw_count)
                cached_meta = await get_cached_asset_metadata(
                    str(asset_id), layer, updated_at_iso, gcs_uri, read_func,
                    skip_bounds=True, known_count=known_count, stored_metadata=meta,
                )
                total_rows = cached_meta["total"]
                columns = normalize_schema_to_list(cached_meta.get("schema"))
                geom_col = cached_meta["geom_col"]

            absolute_total = total_rows
            row_count_changed_by_delta = _delta_layer_changes_row_count(meta)

            if geom_col:
                other_cols = [f'"{col}"' for col in columns if col != geom_col]
                select_clause = ", ".join(other_cols) if other_cols else "1 AS _placeholder"
            else:
                select_clause = "*"

            where_clause = None
            where_params = None
            if fids:
                placeholders = ", ".join(["?" for _ in fids])
                where_clause = f'CAST("{fid_col}" AS VARCHAR) IN ({placeholders})'
                where_params = [str(f) for f in fids]
            elif attribute_rules:
                effective_schema = meta.get("schema")
                schema_name_map, schema_type_map = _build_schema_maps(effective_schema)
                if fid_col.lower() not in schema_name_map:
                    try:
                        schema_meta = await duckdb_service.get_metadata(read_func, schema_only=True)
                        effective_schema = schema_meta.get("schema")
                        schema_name_map, schema_type_map = _build_schema_maps(effective_schema)
                    except Exception:
                        schema_name_map, schema_type_map = _build_schema_maps(effective_schema)
                if not schema_name_map:
                    raise HTTPException(status_code=400, detail="Asset schema unavailable")
                where_clause, where_params = _build_attribute_rule_where(
                    attribute_rules,
                    schema_name_map,
                    schema_type_map,
                )

            try:
                col_names, rows, total_override = await asyncio.wait_for(
                    get_rows_safe(
                        read_func=read_func,
                        columns=columns,
                        geom_col=geom_col,
                        offset=offset,
                        page_size=page_size,
                        select_clause=select_clause,
                        where_clause=where_clause,
                        where_params=where_params,
                    ),
                    timeout=60,
                )
                if total_override is not None:
                    total_rows = total_override
                effective_absolute_total: int | None = None
                if row_count_changed_by_delta:
                    absolute_count_query = duckdb_service.format_query(read_func, select="COUNT(*)")
                    absolute_count_res = await asyncio.wait_for(
                        duckdb_service.run(absolute_count_query, fetch="one"),
                        timeout=60,
                    )
                    effective_absolute_total = int(absolute_count_res[0]) if absolute_count_res else 0
                    absolute_total = effective_absolute_total
                if where_clause:
                    count_query = duckdb_service.format_query(read_func, select="COUNT(*)", where=where_clause)
                    count_res = await asyncio.wait_for(
                        duckdb_service.run(count_query, params=where_params, fetch="one"),
                        timeout=60,
                    )
                    total_rows = count_res[0] if count_res else 0
                elif effective_absolute_total is not None:
                    total_rows = effective_absolute_total
            except asyncio.TimeoutError:
                raise HTTPException(status_code=504, detail="Row fetch timed out. Try a smaller page size or filter.")
            except RuntimeError as e:
                if "duckdb_unsigned_mismatch" not in str(e):
                    raise
                raise HTTPException(
                    status_code=409,
                    detail="Row preview failed due to unsigned integer mismatch. Reprocess the asset.",
                )

        elif target_asset.kind == AssetKind.RASTER:
            raise HTTPException(status_code=400, detail="Row preview not applicable for Raster data.")

        else:
            raise HTTPException(status_code=400, detail=f"Preview not supported for {target_asset.kind} assets with {ext}")

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to read rows for {target_asset.name}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Preview failed: {str(e)}")

    return FileRowsResponse(
        columns=col_names,
        rows=rows,
        total=total_rows,
        absolute_total=absolute_total,
        page=page,
        page_size=page_size,
        is_optimized=primary_af.file_format in {"cog", "geoparquet"},
    )


async def _fetch_feature_bounds_for_fids(
    *,
    asset_id: UUID,
    fids: list[str],
    session: Session,
) -> FileFeatureBoundsResponse:
    if not fids:
        return FileFeatureBoundsResponse(bounds_wgs84=None)

    session_id_str = str(session.id)
    try:
        read_func, _, physical_asset, target_asset = await duckdb_service.resolve_asset_sql(
            str(asset_id), session_id_str
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    meta = target_asset.metadata_ or {}
    fid_col = meta.get("join_field") or (physical_asset.metadata_ or {}).get("join_field") or PRIMARY_FID
    schema_cols = {c.lower() for c in normalize_schema_to_list(meta.get("schema"))}
    if fid_col.lower() not in schema_cols:
        try:
            schema_meta = await duckdb_service.get_metadata(read_func, schema_only=True)
            schema_cols = {c.lower() for c in normalize_schema_to_list(schema_meta.get("schema"))}
        except Exception:
            schema_cols = schema_cols
    if fid_col.lower() not in schema_cols:
        raise HTTPException(status_code=400, detail="Asset does not expose a feature id for selection.")

    src_crs = meta.get("crs") or "EPSG:4326"
    geom_expr = duckdb_service.get_geometry_expression(meta)
    if str(src_crs).upper() not in ("EPSG:4326", "OGC:CRS84", "4326", "WGS84"):
        geom_expr = f"ST_Transform({geom_expr}, '{src_crs}', 'EPSG:4326', true)"

    placeholders = ", ".join(["?" for _ in fids])
    where = f'CAST("{fid_col}" AS VARCHAR) IN ({placeholders})'
    bounds_query = duckdb_service.format_query(
        read_func,
        select=(
            f"GREATEST(-180, MIN(ST_XMin({geom_expr}))) AS minx, "
            f"GREATEST(-90, MIN(ST_YMin({geom_expr}))) AS miny, "
            f"LEAST(180, MAX(ST_XMax({geom_expr}))) AS maxx, "
            f"LEAST(90, MAX(ST_YMax({geom_expr}))) AS maxy"
        ),
        where=where,
        limit=None,
    )

    row = await duckdb_service.run(bounds_query, params=[str(f) for f in fids], fetch="one")
    if not row or any(v is None for v in row):
        return FileFeatureBoundsResponse(bounds_wgs84=None)

    bounds = [float(row[0]), float(row[1]), float(row[2]), float(row[3])]
    if bounds[0] == bounds[2] and bounds[1] == bounds[3]:
        pad = 0.0025
        bounds = [bounds[0] - pad, bounds[1] - pad, bounds[2] + pad, bounds[3] + pad]

    return FileFeatureBoundsResponse(bounds_wgs84=bounds)


@router.get("/supported-formats", response_model=SupportedFormatsResponse)
def get_supported_formats():
    return SupportedFormatsResponse(formats=serialize_supported_formats())


@router.get("", response_model=ListFilesResponse)
async def list_session_files(
    include_action_required: bool = Query(False, description="Include assets waiting for user input"),
    include_processing: bool = Query(False, description="Include assets currently resuming or processing"),
    session: Session = Depends(get_session_by_id),
):
    """List assets in a session."""
    from app.models.files import Asset, AssetStatus, AssetFileStatus
    from app.services.assets.naming import derive_asset_display_name

    db_files = []

    async with db_service.get_session_maker() as db:
        if include_action_required and include_processing:
            status_filter = Asset.status.in_([
                AssetStatus.READY, AssetStatus.ACTION_REQUIRED,
                AssetStatus.PENDING_INGEST, AssetStatus.SCOUTING, AssetStatus.PROCESSING,
            ])
        elif include_action_required:
            # Also include PROCESSING/SCOUTING/PENDING_INGEST assets that were resolved
            # from ACTION_REQUIRED — identified by crs_override already set in metadata
            # by assign_crs_and_resume. Normal pipeline PROCESSING assets are excluded.
            status_filter = or_(
                Asset.status.in_([AssetStatus.READY, AssetStatus.ACTION_REQUIRED]),
                and_(
                    Asset.status.in_([AssetStatus.PROCESSING, AssetStatus.SCOUTING, AssetStatus.PENDING_INGEST]),
                    Asset.metadata_["crs_override"].astext.isnot(None),
                )
            )
        elif include_processing:
            status_filter = Asset.status.in_([
                AssetStatus.READY, AssetStatus.PENDING_INGEST,
                AssetStatus.SCOUTING, AssetStatus.PROCESSING,
            ])
        else:
            status_filter = Asset.status.in_([AssetStatus.READY])

        stmt = (
            select(Asset)
            .where(
                Asset.session_id == session.id,
                status_filter,
                Asset.deleted_at.is_(None)
            )
            .options(selectinload(Asset.files))
            .order_by(Asset.created_at.desc())
        )
        result = await db.execute(stmt)
        assets = result.scalars().all()

        for asset in assets:
            live_files = [f for f in asset.files if f.status == AssetFileStatus.ACTIVE and not f.is_deleted]
            if not live_files and asset.status not in (AssetStatus.PROCESSING, AssetStatus.SCOUTING, AssetStatus.PENDING_INGEST):
                continue

            geoparquet_file = next((f for f in live_files if f.file_format == "geoparquet"), None)
            cog_file = next((f for f in live_files if f.file_format == "cog"), None)
            pmtiles_file = next((f for f in live_files if f.file_format == "pmtiles"), None)
            original_file = next((f for f in live_files if f.purpose == "original"), None)
            primary_file = (
                geoparquet_file
                or cog_file
                or original_file
                or next((f for f in live_files if f.purpose == "data"), live_files[0] if live_files else None)
            )
            file_format = primary_file.file_format if primary_file else "unknown"
            data_file = next((f for f in live_files if f.purpose == "data"), None) or original_file
            size_bytes = data_file.size_bytes if data_file else 0
            size_str = format_file_size(size_bytes)

            meta = dict(asset.metadata_ or {})
            if asset.status == AssetStatus.PROCESSING and not is_catalog_handoff_metadata(meta):
                continue
            crs_raw = meta.get("crs")
            if crs_raw:
                meta.update(derive_crs_display_metadata(crs_raw))
            if crs_raw and "crs_name" not in meta:
                try:
                    from pyproj import CRS as ProjCRS
                    _crs_obj = ProjCRS.from_user_input(crs_raw)
                    meta["crs_name"] = _crs_obj.name
                    meta["crs_type"] = "geographic" if _crs_obj.is_geographic else "projected"
                except Exception:
                    pass
            if asset.kind == "raster":
                if cog_file and cog_file.metadata_:
                    # Surface bands for UI (keep canonical raster_facts/visuals intact)
                    if cog_file.metadata_.get("bands") is not None:
                        meta["bands"] = cog_file.metadata_.get("bands")

            # Mappable logic:
            # - Rasters need a COG
            # - Vectors need a PMTiles file
            can_map = False
            if asset.kind == "raster":
                can_map = bool(cog_file)
            elif asset.kind == "vector":
                can_map = bool(pmtiles_file)

            db_files.append(
                FileInfo(
                    name=asset.name,
                    display_name=derive_asset_display_name(asset.name),
                    asset_id=asset.id,
                    kind=asset.kind.value if hasattr(asset.kind, "value") else asset.kind,
                    size=size_str,
                    size_bytes=size_bytes,
                    last_modified=asset.updated_at.isoformat(),
                    created_at=asset.created_at.isoformat(),
                    file_format=file_format,
                    status=asset.status,
                    blocking_issues=asset.blocking_issues,
                    metadata=meta,
                    asset_role=asset.asset_role,
                    root_asset_id=asset.root_asset_id,
                    parent_asset_id=asset.parent_asset_id,
                    container_asset_id=asset.container_asset_id,
                    can_map=can_map,
                )
            )

    return ListFilesResponse(files=db_files)


@router.get("/container-manifest", response_model=ContainerManifestResponse)
async def get_container_manifest(
    asset_id: UUID = Query(..., description="Parent container asset ID"),
    session: Session = Depends(get_session_by_id),
):
    """Return the discovered inventory for a structured container parent asset."""
    from app.models.files import Asset
    from app.services.assets.semantics import ASSET_ROLE_CONTAINER

    async with db_service.get_session_maker() as db:
        stmt = select(Asset).where(
            Asset.id == asset_id,
            Asset.session_id == session.id,
            Asset.deleted_at.is_(None),
        )
        result = await db.execute(stmt)
        asset = result.scalars().first()
        if not asset:
            raise HTTPException(status_code=404, detail="Asset not found")

        meta = dict(asset.metadata_ or {})
        container_type = meta.get("container_type")
        if asset.asset_role != ASSET_ROLE_CONTAINER and not container_type:
            raise HTTPException(status_code=400, detail="Asset is not a structured container")

        raw_manifest = meta.get("container_manifest") or []
        manifest = raw_manifest if isinstance(raw_manifest, list) else []
        usable = [
            item for item in manifest
            if isinstance(item, dict)
            and item.get("processing_capability") in {"map", "table"}
            and item.get("processing_status") == "ready"
        ]
        failed = [
            item for item in manifest
            if isinstance(item, dict) and item.get("processing_status") == "failed"
        ]
        metadata_only = [
            item for item in manifest
            if isinstance(item, dict) and item.get("processing_capability") == "metadata_only"
        ]
        action_required = [
            item for item in manifest
            if isinstance(item, dict) and item.get("processing_status") == "action_required"
        ]
        hierarchy_groups = meta.get("container_hierarchy_groups") or []
        gdb_metadata = meta.get("filegdb_metadata") or {}
        raster_support = meta.get("container_raster_support") or meta.get("raster_support") or []
        internal_system_tables = [
            item for item in manifest
            if isinstance(item, dict)
            and (
                item.get("gdb_item_type") == "system_table"
                or item.get("processing_error_code") == "filegdb_internal_metadata"
                or str(item.get("source_layer_name") or item.get("name") or "").upper().startswith("GDB_")
            )
        ]

        return ContainerManifestResponse(
            asset_id=asset.id,
            container_type=container_type or meta.get("file_format"),
            source_filename=meta.get("source_filename"),
            processing_status=meta.get("container_processing_status"),
            child_count=int(meta.get("container_child_count") or len(manifest)),
            usable_child_count=int(meta.get("container_usable_child_count") or len(usable)),
            failed_child_count=int(meta.get("container_failed_child_count") or len(failed)),
            metadata_only_count=int(meta.get("container_metadata_only_count") or len(metadata_only)),
            action_required_count=int(meta.get("container_action_required_child_count") or len(action_required)),
            vector_child_count=int(meta.get("container_vector_child_count") or 0),
            raster_child_count=int(meta.get("container_raster_child_count") or 0),
            table_child_count=int(meta.get("container_table_child_count") or 0),
            advanced_metadata_count=int(meta.get("container_advanced_metadata_count") or 0),
            hierarchy_groups=hierarchy_groups if isinstance(hierarchy_groups, list) else [],
            domains=gdb_metadata.get("domains") if isinstance(gdb_metadata.get("domains"), list) else [],
            subtypes=gdb_metadata.get("subtypes") if isinstance(gdb_metadata.get("subtypes"), list) else [],
            relationships=gdb_metadata.get("relationships") if isinstance(gdb_metadata.get("relationships"), list) else [],
            attachments=gdb_metadata.get("attachments") if isinstance(gdb_metadata.get("attachments"), list) else [],
            spatial_refs=gdb_metadata.get("spatial_refs") if isinstance(gdb_metadata.get("spatial_refs"), list) else [],
            internal_system_tables=internal_system_tables,
            raster_support=raster_support if isinstance(raster_support, list) else [],
            runtime_capabilities=meta.get("container_runtime_capabilities") if isinstance(meta.get("container_runtime_capabilities"), dict) else {},
            rebuild_support=meta.get("container_rebuild_support") if isinstance(meta.get("container_rebuild_support"), dict) else {},
            manifest=manifest,
        )


@router.post("/rebuild-container", response_model=RebuildContainerResponse, status_code=202)
async def rebuild_container(
    body: RebuildContainerRequest,
    session: Session = Depends(get_session_by_id),
):
    """Create an export job that rebuilds supported container children into a new package."""
    from app.models.files import Asset
    from app.models.exports import Export, ExportStatus
    from app.services.assets.semantics import ASSET_ROLE_CONTAINER
    from app.core.execution.dispatcher import TaskDispatcher
    from app.services.assets.naming import derive_asset_display_name
    from sqlalchemy import select

    async with db_service.get_session_maker() as db:
        stmt = select(Asset).where(
            Asset.id == body.asset_id,
            Asset.session_id == session.id,
            Asset.deleted_at.is_(None),
        )
        result = await db.execute(stmt)
        asset = result.scalars().first()
        if not asset:
            raise HTTPException(status_code=404, detail="Asset not found")

        meta = dict(asset.metadata_ or {})
        if asset.asset_role != ASSET_ROLE_CONTAINER and not meta.get("container_type"):
            raise HTTPException(status_code=400, detail="Asset is not a structured container")
        if str(meta.get("container_type") or meta.get("file_format") or "").lower() != "filegdb":
            raise HTTPException(status_code=400, detail="Only FileGDB rebuild is supported.")

        existing = await db.execute(
            select(Export).where(
                Export.asset_id == asset.id,
                Export.session_id == session.id,
                Export.requested_format == "filegdb",
                Export.status.in_([ExportStatus.PENDING, ExportStatus.PROCESSING, ExportStatus.READY]),
            )
        )
        existing_export = existing.scalar_one_or_none()
        if existing_export is not None:
            return RebuildContainerResponse(
                asset_id=asset.id,
                status=existing_export.status,
                message="A rebuilt GDB export is already active for this container.",
                export_id=existing_export.id,
                task_id=existing_export.created_by_task_id,
            )

        display_name = derive_asset_display_name(asset.name) or asset.name
        export = Export(
            asset_id=asset.id,
            user_id=asset.user_id,
            session_id=session.id,
            requested_format="filegdb",
            status=ExportStatus.PENDING,
            metadata_={
                "asset_name": display_name,
                "asset_kind": asset.kind,
                "container_rebuild": True,
                "container_type": "filegdb",
                "include_derived_outputs": body.include_derived_outputs,
            },
        )
        db.add(export)
        await db.commit()
        await db.refresh(export)

        try:
            task = await TaskDispatcher.dispatch(
                session_id=str(session.id),
                name="export_asset",
                args={
                    "asset_id": str(asset.id),
                    "export_id": str(export.id),
                    "requested_format": "filegdb",
                    "include_derived_outputs": body.include_derived_outputs,
                },
                user_id=asset.user_id,
                description=f"Rebuild {asset.name} as FileGDB",
            )
        except Exception as exc:
            export.status = ExportStatus.FAILED
            export.metadata_ = {**(export.metadata_ or {}), "error_message": str(exc)[:500]}
            await db.commit()
            raise HTTPException(status_code=500, detail="Failed to create rebuild task") from exc

        export.created_by_task_id = task.id
        export.status = ExportStatus.PROCESSING
        await db.commit()

        return RebuildContainerResponse(
            asset_id=asset.id,
            status="processing",
            message="Rebuilt GDB export started.",
            export_id=export.id,
            task_id=task.id,
        )


@router.patch("/assign-crs", response_model=AssignCrsResponse)
async def assign_asset_crs(
    body: AssignCrsRequest,
    session: Session = Depends(get_session_by_id),
):
    """Assign a CRS to an action-required asset and resume processing."""
    from app.models.files import Asset, AssetStatus
    from app.services.assets.service import asset_service

    async with db_service.get_session_maker() as db:
        stmt = select(Asset).where(
            Asset.id == body.asset_id,
            Asset.session_id == session.id,
            Asset.deleted_at.is_(None),
        )
        result = await db.execute(stmt)
        asset = result.scalars().first()
        if not asset:
            raise HTTPException(status_code=404, detail="Asset not found")
        if asset.status != AssetStatus.ACTION_REQUIRED:
            raise HTTPException(status_code=400, detail="Asset is not waiting for CRS assignment")

        try:
            updated = await asset_service.assign_crs_and_resume(db, asset.id, body.crs)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        response_meta = dict(updated.metadata_ or {})
        crs_raw = response_meta.get("crs")
        if crs_raw:
            response_meta.update(derive_crs_display_metadata(crs_raw))

        return AssignCrsResponse(
            asset_id=updated.id,
            status=updated.status,
            metadata=response_meta,
            blocking_issues=updated.blocking_issues,
        )


@router.get("/download")
async def download_file(
    asset_id: UUID = Query(..., description="The unique ID of the asset to download"),
    session_id: str = Query(...),
    token: str = Query(...),
):
    """Generate a signed GCS URL for direct client download."""
    from app.models.files import Asset
    from app.services.storage.factory import get_storage_provider
    from uuid import UUID as _UUID

    try:
        user_id, _sid = verify_token(token)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    async with db_service.get_session_maker() as db:
        stmt = (
            select(Asset)
            .where(
                Asset.id == asset_id,
                Asset.session_id == _UUID(session_id),
                Asset.deleted_at.is_(None)
            )
            .options(selectinload(Asset.files))
        )
        result = await db.execute(stmt)
        asset = result.scalars().first()
        if not asset:
            raise HTTPException(status_code=404, detail="Asset not found")
        if not asset.live_files:
            raise HTTPException(status_code=404, detail="Asset has no files")

        primary_file = asset.primary
        if not primary_file:
            raise HTTPException(status_code=404, detail="Asset has no valid data files")
        storage_path = primary_file.storage_path

    storage_provider = get_storage_provider()

    try:
        # Use the asset name for download filename (do not move/rename storage object).
        # derive_asset_display_name strips any extension that leaked into asset.name
        # (defensive guard for legacy DB rows created before the manifest fix).
        from app.services.assets.naming import derive_asset_display_name
        base, ext = os.path.splitext(primary_file.filename or "")
        download_name = f"{derive_asset_display_name(asset.name)}{ext}" if ext else derive_asset_display_name(asset.name)
        signed_url = await storage_provider.get_download_url(
            bucket=settings.storage.gcs_bucket, key=storage_path, filename=download_name
        )
        from fastapi.responses import RedirectResponse
        return RedirectResponse(url=signed_url)
    except Exception as e:
        logger.error(f"Failed to generate signed download URL: {e}")
        raise HTTPException(status_code=500, detail="Failed to generate download link")


@router.get("/rows", response_model=FileRowsResponse)
async def get_file_rows(
    asset_id: UUID = Query(..., description="The unique ID of the asset to preview"),
    page: int = Query(1, ge=1),
    page_size: int = Query(15, ge=1, le=100),
    fids: str | None = Query(None, description="Comma-separated list of FIDs to filter by"),
    layer: str | None = Query(None),
    session=Depends(get_session_by_id),
):
    """Get paginated rows from tabular or spatial files."""
    parsed_fids = [f.strip() for f in fids.split(",")] if fids else []
    return await _fetch_file_rows(
        asset_id=asset_id,
        page=page,
        page_size=page_size,
        session=session,
        fids=parsed_fids,
        layer=layer,
    )


@router.post("/rows/selection", response_model=FileRowsResponse)
async def get_file_rows_for_selection(
    body: FileFeatureIdListRequest,
    page: int = Query(1, ge=1),
    page_size: int = Query(15, ge=1, le=100),
    session=Depends(get_session_by_id),
):
    """Get paginated rows for an explicit feature selection using request body FIDs."""
    return await _fetch_file_rows(
        asset_id=body.asset_id,
        page=page,
        page_size=page_size,
        session=session,
        fids=body.fids,
        layer=body.layer,
    )


@router.post("/rows/query", response_model=FileRowsResponse)
async def query_file_rows(
    body: FileRowsQueryRequest,
    session=Depends(get_session_by_id),
):
    """Get paginated rows filtered directly by attribute rules."""
    return await _fetch_file_rows(
        asset_id=body.asset_id,
        page=body.page,
        page_size=body.page_size,
        session=session,
        layer=body.layer,
        attribute_rules=body.rules,
    )

@router.get("/feature", response_model=FileFeatureResponse)
async def get_file_feature(
    asset_id: UUID = Query(..., description="The unique ID of the asset to query"),
    fid: str = Query(..., description="Feature ID value"),
    layer: str | None = Query(None),
    session=Depends(get_session_by_id),
):
    """Return a single feature geometry by fid for highlighting on the map."""
    session_id_str = str(session.id)
    try:
        read_func, _, physical_asset, target_asset = await duckdb_service.resolve_asset_sql(
            str(asset_id), session_id_str
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    meta = target_asset.metadata_ or {}
    fid_col = meta.get("join_field") or (physical_asset.metadata_ or {}).get("join_field") or PRIMARY_FID
    schema_cols = {c.lower() for c in normalize_schema_to_list(meta.get("schema"))}
    if fid_col.lower() not in schema_cols:
        try:
            schema_meta = await duckdb_service.get_metadata(read_func, schema_only=True)
            schema_cols = {c.lower() for c in normalize_schema_to_list(schema_meta.get("schema"))}
        except Exception:
            schema_cols = schema_cols
    if fid_col.lower() not in schema_cols:
        raise HTTPException(status_code=400, detail="Asset does not expose a feature id for selection.")

    src_crs = meta.get("crs") or "EPSG:4326"
    geom_expr = duckdb_service.get_geometry_expression(meta)
    if str(src_crs).upper() not in ("EPSG:4326", "OGC:CRS84", "4326", "WGS84"):
        geom_expr = f"ST_Transform({geom_expr}, '{src_crs}', 'EPSG:4326', true)"
    where = f'CAST("{fid_col}" AS VARCHAR) = ?'
    data_query = duckdb_service.format_query(
        read_func,
        select=f"ST_AsGeoJSON(ST_Force2D({geom_expr})) AS geometry",
        where=where,
        limit=1,
    )

    result = await duckdb_service.run(data_query, params=[str(fid)], fetch="one")
    if not result or not result[0]:
        raise HTTPException(status_code=404, detail="Feature not found.")

    try:
        # 🚀 Offload heavy JSON parsing to threadpool
        geometry = await anyio.to_thread.run_sync(json.loads, result[0])
    except Exception:
        raise HTTPException(status_code=500, detail="Failed to parse feature geometry.")

    return FileFeatureResponse(fid=str(fid), geometry=geometry)


@router.get("/feature_page", response_model=FileFeaturePageResponse)
async def get_file_feature_page(
    asset_id: UUID = Query(..., description="The unique ID of the asset to query"),
    fid: str = Query(..., description="Feature ID value"),
    page_size: int = Query(10, ge=1, le=100, description="Page size used in the table"),
    session=Depends(get_session_by_id),
):
    """Return which preview page contains the given feature id."""
    session_id_str = str(session.id)
    try:
        read_func, _, physical_asset, target_asset = await duckdb_service.resolve_asset_sql(
            str(asset_id), session_id_str
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    if target_asset.kind not in [AssetKind.VECTOR, AssetKind.TABULAR]:
        raise HTTPException(status_code=400, detail="Feature page lookup is only supported for vector and tabular assets.")

    meta = target_asset.metadata_ or {}
    fid_col = meta.get("join_field") or (physical_asset.metadata_ or {}).get("join_field") or PRIMARY_FID

    try:
        query = f"""
            WITH numbered AS (
                SELECT
                    CAST("{fid_col}" AS VARCHAR) AS located_fid,
                    ROW_NUMBER() OVER () AS row_number
                FROM (SELECT "{fid_col}" FROM {read_func})
            )
            SELECT row_number
            FROM numbered
            WHERE located_fid = ?
            LIMIT 1
        """
        result = await duckdb_service.run(query, params=[str(fid)], fetch="one")
    except Exception as e:
        logger.error(f"Failed to locate feature page for {asset_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to locate feature page.")

    if not result:
        raise HTTPException(status_code=404, detail="Feature not found in table preview.")

    row_number = int(result[0])
    page = ((row_number - 1) // page_size) + 1

    return FileFeaturePageResponse(
        fid=str(fid),
        page=page,
        page_size=page_size,
        row_number=row_number,
    )


@router.get("/features", response_model=FileFeaturesResponse)
async def get_file_features(
    asset_id: UUID = Query(..., description="The unique ID of the asset to query"),
    fids: str = Query(..., description="Comma-separated list of Feature ID values"),
    include_geometry: bool = Query(True, description="Whether to include geometry in the response"),
    session=Depends(get_session_by_id),
):
    """Return multiple feature geometries by fids for highlighting on the map."""
    fids = [f.strip() for f in fids.split(",")] if fids else []
    if not fids:
        return FileFeaturesResponse(features=[])

    session_id_str = str(session.id)
    try:
        read_func, _, physical_asset, target_asset = await duckdb_service.resolve_asset_sql(
            str(asset_id), session_id_str
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    meta = target_asset.metadata_ or {}
    fid_col = meta.get("join_field") or (physical_asset.metadata_ or {}).get("join_field") or PRIMARY_FID
    schema_cols = {c.lower() for c in normalize_schema_to_list(meta.get("schema"))}
    if fid_col.lower() not in schema_cols:
        try:
            schema_meta = await duckdb_service.get_metadata(read_func, schema_only=True)
            schema_cols = {c.lower() for c in normalize_schema_to_list(schema_meta.get("schema"))}
        except Exception:
            schema_cols = schema_cols
    if fid_col.lower() not in schema_cols:
        raise HTTPException(status_code=400, detail="Asset does not expose a feature id for selection.")

    geom_col = duckdb_service.detect_geometry_column(meta)

    # Use IN clause for efficiency
    placeholders = ", ".join(["?" for _ in fids])
    where = f'CAST("{fid_col}" AS VARCHAR) IN ({placeholders})'

    # Build select clause, excluding the raw geometry column
    if geom_col:
        meta_schema_cols = normalize_schema_to_list(meta.get("schema"))
        if not meta_schema_cols:
            try:
                schema_meta = await duckdb_service.get_metadata(read_func, schema_only=True)
                meta_schema_cols = normalize_schema_to_list(schema_meta.get("schema"))
            except Exception:
                meta_schema_cols = []
        other_cols = [f'"{col}"' for col in meta_schema_cols if col != geom_col]
        select_clause = ", ".join(other_cols) if other_cols else f'CAST("{fid_col}" AS VARCHAR) AS "{fid_col}"'
    else:
        select_clause = "*"

    if include_geometry and geom_col:
        src_crs = meta.get("crs") or "EPSG:4326"
        geom_expr = duckdb_service.get_geometry_expression(meta)
        if str(src_crs).upper() not in ("EPSG:4326", "OGC:CRS84", "4326", "WGS84"):
            geom_expr = f"ST_Transform({geom_expr}, '{src_crs}', 'EPSG:4326', true)"
        full_select = f'{select_clause}, ST_AsGeoJSON(ST_Force2D({geom_expr})) AS _griidai_geometry'
    else:
        full_select = select_clause

    data_query = duckdb_service.format_query(
        read_func,
        select=full_select,
        where=where,
        limit=len(fids),
    )

    arrow_table = await duckdb_service.run(data_query, params=[str(f) for f in fids], fetch="arrow")

    rows = arrow_to_records(arrow_table)

    # 🚀 Offload heavy multi-feature JSON parsing and processing to threadpool
    def _process_features_sync(rows_data, fid_col_name):
        features_list = []
        for row in rows_data:
            try:
                geom_str = row.pop("_griidai_geometry", None)
                fid_val = str(row.get(fid_col_name, ""))
                geometry = json.loads(geom_str) if geom_str else None
                features_list.append(FileFeatureResponse(
                    fid=fid_val,
                    geometry=geometry,
                    properties=row,
                ))
            except Exception:
                continue
        return features_list

    features = await anyio.to_thread.run_sync(_process_features_sync, rows, fid_col)

    return FileFeaturesResponse(features=features)


@router.get("/feature_bounds", response_model=FileFeatureBoundsResponse)
async def get_file_feature_bounds(
    asset_id: UUID = Query(..., description="The unique ID of the asset to query"),
    fids: str = Query(..., description="Comma-separated list of Feature ID values"),
    session=Depends(get_session_by_id),
):
    """Return WGS84 bounds for multiple feature IDs."""
    parsed_fids = [f.strip() for f in fids.split(",")] if fids else []
    return await _fetch_feature_bounds_for_fids(asset_id=asset_id, fids=parsed_fids, session=session)


@router.post("/feature_bounds/query", response_model=FileFeatureBoundsResponse)
async def get_file_feature_bounds_query(
    body: FileFeatureIdListRequest,
    session=Depends(get_session_by_id),
):
    """Return WGS84 bounds for multiple feature IDs passed in the request body."""
    parsed_fids = [str(f).strip() for f in (body.fids or []) if str(f).strip()]
    return await _fetch_feature_bounds_for_fids(asset_id=body.asset_id, fids=parsed_fids, session=session)


@router.post("/feature_ids", response_model=FeatureIdQueryResponse)
async def get_feature_ids_by_attributes(
    body: FeatureIdQueryRequest,
    session=Depends(get_session_by_id),
):
    """Return feature ids matching a simple AND filter."""
    session_id_str = str(session.id)
    if not body.rules or len(body.rules) > 3:
        raise HTTPException(status_code=400, detail="Provide 1–3 rules")

    try:
        read_func, _, physical_asset, target_asset = await duckdb_service.resolve_asset_sql(
            str(body.asset_id), session_id_str
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    meta = target_asset.metadata_ or {}
    fid_col = meta.get("join_field") or (physical_asset.metadata_ or {}).get("join_field") or PRIMARY_FID
    effective_schema = meta.get("schema")
    schema_name_map, schema_type_map = _build_schema_maps(effective_schema)
    if fid_col.lower() not in schema_name_map:
        try:
            schema_meta = await duckdb_service.get_metadata(read_func, schema_only=True)
            effective_schema = schema_meta.get("schema")
            schema_name_map, schema_type_map = _build_schema_maps(effective_schema)
        except Exception:
            schema_name_map, schema_type_map = _build_schema_maps(effective_schema)
    if not schema_name_map:
        raise HTTPException(status_code=400, detail="Asset schema unavailable")
    where, params = _build_attribute_rule_where(body.rules, schema_name_map, schema_type_map)
    limit = max(1, min(int(body.limit or 20000), 50000))

    query = duckdb_service.format_query(
        read_func,
        select=f'CAST("{fid_col}" AS VARCHAR) AS fid',
        where=where,
        limit=limit,
    )

    rows = await duckdb_service.run(query, params=params, fetch="all")
    
    # 🚀 Offload potentially massive string conversion loop to threadpool
    def _process_fids_sync(rows_data):
        return [str(r[0]) for r in rows_data if r and r[0] is not None]

    fids = await anyio.to_thread.run_sync(_process_fids_sync, rows)

    return FeatureIdQueryResponse(fids=fids)


@router.post("/edits/dry-run", response_model=VectorEditDryRunResponse)
async def dry_run_vector_edit(
    body: VectorEditDryRunRequest,
    session=Depends(get_session_by_id),
):
    from app.services.gis.vector.edit_layer import vector_edit_layer_service

    async with db_service.get_session_maker() as db:
        result = await vector_edit_layer_service.dry_run(
            db=db,
            session_id=session.id,
            asset_id=body.asset_id,
            operation=body.operation,
            fids=body.fids,
            column=body.column,
            value=body.value,
            rows=body.rows,
        )
        return VectorEditDryRunResponse(
            asset_id=body.asset_id,
            operation=result["operation"],
            operation_id=result["operation_id"],
            row_count=int(result.get("affected_count") or 0),
            safety_level=result.get("safety_level") or "small",
            proposed_changes=result.get("resolved_changes") or {},
            warnings=result.get("warnings") or [],
        )


async def _execute_confirmed_vector_edit(asset_id: UUID, operation_id: str | None, session) -> VectorEditResponse:
    if not operation_id:
        raise HTTPException(status_code=409, detail="Dry-run confirmation is required before editing")
    from app.services.gis.vector.edit_layer import vector_edit_layer_service

    async with db_service.get_session_maker() as db:
        result = await vector_edit_layer_service.execute(
            db=db,
            session_id=session.id,
            asset_id=asset_id,
            operation_id=operation_id,
        )
        return VectorEditResponse(
            asset_id=asset_id,
            operation=result["operation"],
            message=result["message"],
            row_count=result.get("row_count"),
            edit_seq=result.get("edit_seq"),
            delta_layer=result.get("delta_layer"),
            compaction_required=result.get("compaction_required"),
            compaction_reasons=result.get("compaction_reasons"),
            affected_bbox=result.get("affected_bbox"),
            map_freshness=result.get("map_freshness"),
        )


@router.post("/edits/update-rows", response_model=VectorEditResponse)
async def update_vector_rows(
    body: UpdateRowsEditRequest,
    session=Depends(get_session_by_id),
):
    return await _execute_confirmed_vector_edit(body.asset_id, body.operation_id, session)


@router.post("/edits/delete-rows", response_model=VectorEditResponse)
async def delete_vector_rows(
    body: DeleteRowsEditRequest,
    session=Depends(get_session_by_id),
):
    return await _execute_confirmed_vector_edit(body.asset_id, body.operation_id, session)


@router.post("/edits/insert-rows", response_model=VectorEditResponse)
async def insert_vector_rows(
    body: InsertRowsEditRequest,
    session=Depends(get_session_by_id),
):
    return await _execute_confirmed_vector_edit(body.asset_id, body.operation_id, session)


@router.delete("", response_model=DeleteFileResponse)
async def delete_file(
    asset_id: UUID = Query(..., description="The unique ID of the asset to delete"),
    session: Session = Depends(get_session_by_id),
):
    """Soft-delete an asset and its associated files from storage."""
    from app.models.files import Asset
    from app.services.assets.cleanup import asset_cleanup_service

    async with db_service.get_session_maker() as db:
        stmt = select(Asset).where(
            Asset.id == asset_id,
            Asset.session_id == session.id,
            Asset.deleted_at.is_(None),
        )
        result = await db.execute(stmt)
        asset = result.scalars().first()

        if not asset:
            raise HTTPException(status_code=404, detail="Asset not found")
    try:
        await asset_cleanup_service.cleanup_asset(asset_id, reason="Asset deleted by user", include_related_assets=True)
        logger.info(f"Asset '{asset.name}' ({asset_id}) soft-deleted successfully.")
        msg = f"Asset '{asset.name}' deleted successfully"
        return DeleteFileResponse(message=msg)
    except Exception as e:
        logger.error(f"Failed to delete asset {asset_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to delete asset: {str(e)}")


@router.patch("/rename", response_model=RenameAssetResponse)
async def rename_file(
    body: RenameAssetRequest,
    session: Session = Depends(get_session_by_id),
):
    """Rename an asset without moving the physical storage object."""
    from app.models.files import Asset
    from app.services.assets.naming import normalize_asset_name
    from app.services.assets.service import asset_service

    new_name = normalize_asset_name(body.name or "", default="")
    if not new_name:
        raise HTTPException(status_code=422, detail="Invalid asset name")

    async with db_service.get_session_maker() as db:
        stmt = (
            select(Asset)
            .where(
                Asset.id == body.asset_id,
                Asset.session_id == session.id,
                Asset.deleted_at.is_(None),
            )
        )
        result = await db.execute(stmt)
        asset = result.scalars().first()

        if not asset:
            raise HTTPException(status_code=404, detail="Asset not found")

        if asset.name != new_name:
            new_name = await asset_service.ensure_unique_name(db, session.id, new_name)
        asset.name = new_name
        db.add(asset)
        await db.commit()
        await db.refresh(asset)

    return RenameAssetResponse(asset_id=asset.id, name=asset.name)


@router.get("/storage/usage", response_model=StorageUsageResponse)
async def get_storage_usage(user: User = Depends(get_current_user)):
    """Get total storage used across all sessions for the current user."""
    from app.models.files import Asset, AssetFile, Upload, UploadStatus
    from app.services.assets.service import asset_service as _asset_service, is_storage_countable_asset_file

    total_bytes = 0
    pending_upload_bytes = 0
    total_assets = 0
    session_count = 0

    all_files: List[StorageFileInfo] = []

    async with db_service.get_session_maker() as db:
        # Authoritative total — same calculation enforce_quota uses (single source of truth)
        total_bytes = await _asset_service.get_user_used_storage_bytes(db, user.id)

        total_assets_stmt = (
            select(func.count(Asset.id))
            .where(
                Asset.user_id == user.id,
                Asset.deleted_at.is_(None),
            )
        )
        total_assets = int((await db.execute(total_assets_stmt)).scalar() or 0)

        session_count_stmt = (
            select(func.count(func.distinct(Asset.session_id)))
            .select_from(AssetFile)
            .join(Asset, AssetFile.asset_id == Asset.id)
            .where(
                Asset.user_id == user.id,
                Asset.deleted_at.is_(None),
                is_storage_countable_asset_file(Asset, AssetFile),
            )
        )
        session_count = int((await db.execute(session_count_stmt)).scalar() or 0)

        # Pending uploads — needed for the separate pending_upload_bytes display field
        pending_stmt = (
            select(func.coalesce(func.sum(Upload.file_size), 0))
            .select_from(Upload)
            .join(Asset, Upload.asset_id == Asset.id)
            .where(
                Asset.user_id == user.id,
                Asset.deleted_at.is_(None),
                Upload.status.in_([UploadStatus.UPLOADING, UploadStatus.COMPLETING]),
            )
        )
        pending_upload_bytes = int((await db.execute(pending_stmt)).scalar() or 0)

        # Per-file listing mirrors the storage accounting predicate exactly.
        files_stmt = (
            select(AssetFile, Asset)
            .join(Asset, AssetFile.asset_id == Asset.id)
            .where(
                Asset.user_id == user.id,
                Asset.deleted_at.is_(None),
                is_storage_countable_asset_file(Asset, AssetFile),
            )
        )
        result = await db.execute(files_stmt)
        for af, asset in result.all():
            size = af.size_bytes or 0
            meta = dict(asset.metadata_ or {})

            can_map = False
            if asset.kind == "raster":
                can_map = bool(asset.cog)
            elif asset.kind == "vector":
                can_map = bool(asset.pmtiles)

            all_files.append(
                StorageFileInfo(
                    name=af.filename,
                    asset_id=asset.id,
                    kind=asset.kind.value if hasattr(asset.kind, "value") else asset.kind,
                    size=format_file_size(size),
                    size_bytes=size,
                    last_modified=af.updated_at.isoformat() if af.updated_at else asset.updated_at.isoformat(),
                    created_at=af.created_at.isoformat() if af.created_at else asset.created_at.isoformat(),
                    file_format=af.file_format,
                    status=asset.status,
                    metadata=meta,
                    session_id=asset.session_id,
                    session_name=f"Session {str(asset.session_id)[:8]}..." if asset.session_id else None,
                    can_map=can_map,
                )
            )

        # Ready exports — ephemeral but occupy real GCS space until they expire.
        try:
            from app.models.exports import Export, ExportStatus as _ExportStatus
            exports_stmt = (
                select(Export, Asset)
                .join(Asset, Export.asset_id == Asset.id)
                .outerjoin(Session, Export.session_id == Session.id)
                .where(
                    Export.user_id == user.id,
                    Export.status == _ExportStatus.READY,
                    Export.size_bytes.isnot(None),
                    Session.deleted_at.is_(None),
                )
            )
            export_result = await db.execute(exports_stmt)
            for exp, asset in export_result.all():
                size = exp.size_bytes or 0
                all_files.append(
                    StorageFileInfo(
                        name=f"{asset.name}.{exp.requested_format}",
                        asset_id=exp.asset_id,
                        kind=asset.kind.value if hasattr(asset.kind, "value") else asset.kind,
                        size=format_file_size(size),
                        size_bytes=size,
                        last_modified=exp.updated_at.isoformat() if exp.updated_at else exp.created_at.isoformat(),
                        created_at=exp.created_at.isoformat(),
                        file_format=exp.requested_format,
                        status="export",
                        session_id=exp.session_id,
                        session_name=f"Session {str(exp.session_id)[:8]}..." if exp.session_id else None,
                        can_map=False,
                    )
                )
        except Exception as e:
            logger.warning(f"Could not fetch exports for storage usage (table might not exist): {e}")

    from app.services.config_service import config_service
    max_storage_gb = await config_service.get_async("quota.storage_gb")
    quota_limit_bytes = int(max_storage_gb * 1024 * 1024 * 1024)
    remaining_bytes = max(quota_limit_bytes - total_bytes, 0)

    return StorageUsageResponse(
        total_bytes=total_bytes,
        total_size=format_file_size(total_bytes),
        total_assets=total_assets,
        pending_upload_bytes=pending_upload_bytes,
        pending_upload_size=format_file_size(pending_upload_bytes),
        session_count=session_count,
        max_storage_gb=max_storage_gb,
        remaining_bytes=remaining_bytes,
        remaining_size=format_file_size(remaining_bytes),
        files=all_files,
    )
