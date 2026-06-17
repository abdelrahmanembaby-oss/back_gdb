from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, Callable


DELTA_FORMAT = "griidai-vector-delta-v1"
FID_COLUMN = "griidai_fid"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _as_path_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, list):
        return [str(v) for v in value if str(v)]
    return [str(value)]


def empty_schema_overlay() -> dict[str, Any]:
    return {
        "renames": {},
        "hidden_columns": [],
        "added_columns": [],
        "updated_at": None,
    }


def normalize_delta_layer_metadata(delta: dict[str, Any] | None) -> dict[str, Any]:
    src = deepcopy(delta or {})
    paths = src.get("paths") if isinstance(src.get("paths"), dict) else {}
    stats = src.get("stats") if isinstance(src.get("stats"), dict) else {}
    overlay = src.get("schema_overlay") if isinstance(src.get("schema_overlay"), dict) else {}

    normalized = {
        "format": src.get("format") or DELTA_FORMAT,
        "enabled": bool(src.get("enabled", True)),
        "fid_column": src.get("fid_column") or FID_COLUMN,
        "edit_seq": int(src.get("edit_seq") or 0),
        "paths": {
            "updates": paths.get("updates") or [],
            "deletes": paths.get("deletes") or [],
            "inserts": paths.get("inserts") or [],
        },
        "stats": {
            "row_updates": int(stats.get("row_updates") or 0),
            "row_deletes": int(stats.get("row_deletes") or 0),
            "row_inserts": int(stats.get("row_inserts") or 0),
            "sidecar_count": int(stats.get("sidecar_count") or 0),
            "byte_size": int(stats.get("byte_size") or 0),
        },
        "schema_overlay": merge_schema_overlay(
            empty_schema_overlay(),
            renames=overlay.get("renames") or {},
            hidden_columns=overlay.get("hidden_columns") or [],
            added_columns=overlay.get("added_columns") or [],
            updated_at=overlay.get("updated_at"),
        ),
        "affected_bbox": src.get("affected_bbox"),
        "map_freshness": src.get("map_freshness") or "fresh",
        "compaction_required": bool(src.get("compaction_required", False)),
        "compaction_reasons": list(src.get("compaction_reasons") or []),
        "updated_at": src.get("updated_at"),
    }
    return normalized


def validate_delta_layer_metadata(delta: dict[str, Any] | None) -> list[str]:
    errors: list[str] = []
    if not isinstance(delta, dict):
        return ["delta_layer_not_object"]
    if delta.get("format") != DELTA_FORMAT:
        errors.append("invalid_delta_format")
    if not delta.get("fid_column"):
        errors.append("missing_fid_column")
    paths = delta.get("paths")
    if not isinstance(paths, dict):
        errors.append("missing_paths")
    else:
        for key in ("updates", "deletes", "inserts"):
            if key not in paths:
                errors.append(f"missing_path_bucket:{key}")
    if not isinstance(delta.get("stats"), dict):
        errors.append("missing_stats")
    return errors


def ensure_delta_layer_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    out = deepcopy(metadata or {})
    delta = normalize_delta_layer_metadata(out.get("delta_layer"))
    out["delta_layer"] = delta
    runtime = out.get("tile_runtime")
    if isinstance(runtime, dict):
        runtime = deepcopy(runtime)
        runtime["delta_layer"] = delta
        out["tile_runtime"] = runtime
    return out


def merge_schema_overlay(
    base: dict[str, Any] | None,
    *,
    renames: dict[str, str] | None = None,
    hidden_columns: list[str] | None = None,
    added_columns: list[dict[str, Any]] | None = None,
    updated_at: str | None = None,
) -> dict[str, Any]:
    out = deepcopy(base or empty_schema_overlay())
    existing_renames = dict(out.get("renames") or {})

    if renames:
        for source, visible in renames.items():
            physical_source = source
            for old_source, current_visible in list(existing_renames.items()):
                if current_visible == source:
                    physical_source = old_source
                    existing_renames.pop(old_source, None)
                    break
            existing_renames[str(physical_source)] = str(visible)
    out["renames"] = existing_renames

    hidden = list(out.get("hidden_columns") or [])
    for name in hidden_columns or []:
        if name not in hidden:
            hidden.append(str(name))
    out["hidden_columns"] = hidden

    added_by_name = {
        str(item.get("name")): dict(item)
        for item in out.get("added_columns") or []
        if isinstance(item, dict) and item.get("name")
    }
    for item in added_columns or []:
        if isinstance(item, dict) and item.get("name"):
            added_by_name[str(item["name"])] = dict(item)
    out["added_columns"] = list(added_by_name.values())
    out["updated_at"] = updated_at or out.get("updated_at") or _utc_now()
    return out


def apply_schema_overlay_to_schema(schema: list[dict[str, Any]], delta_layer: dict[str, Any] | None) -> list[dict[str, Any]]:
    delta = normalize_delta_layer_metadata(delta_layer)
    overlay = delta.get("schema_overlay") or {}
    renames = overlay.get("renames") or {}
    hidden = {str(v) for v in overlay.get("hidden_columns") or []}

    result: list[dict[str, Any]] = []
    for field in schema or []:
        if not isinstance(field, dict) or not field.get("name"):
            continue
        source_name = str(field.get("source_name") or field["name"])
        visible_name = str(renames.get(source_name) or renames.get(field["name"]) or field["name"])
        if visible_name in hidden or source_name in hidden:
            continue
        item = dict(field)
        item["name"] = visible_name
        if source_name != visible_name:
            item["source_name"] = source_name
        result.append(item)

    existing = {str(item.get("name")) for item in result}
    for added in overlay.get("added_columns") or []:
        if not isinstance(added, dict) or not added.get("name"):
            continue
        if str(added["name"]) in existing or str(added["name"]) in hidden:
            continue
        result.append({"name": str(added["name"]), "type": str(added.get("type") or "VARCHAR")})
    return result


def _quote_identifier(name: str) -> str:
    return f'"{str(name).replace(chr(34), chr(34) + chr(34))}"'


def _sql_literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


def build_schema_projection_sql(
    *,
    schema: list[dict[str, Any]],
    delta_layer: dict[str, Any] | None,
    available_columns: set[str] | None = None,
) -> str:
    delta = normalize_delta_layer_metadata(delta_layer)
    overlay = delta.get("schema_overlay") or {}
    renames = overlay.get("renames") or {}
    hidden = {str(v) for v in overlay.get("hidden_columns") or []}
    available = set(available_columns or [])
    parts: list[str] = []

    for field in schema or []:
        if not isinstance(field, dict) or not field.get("name"):
            continue
        source = str(field.get("source_name") or field["name"])
        visible = str(renames.get(source) or renames.get(field["name"]) or field["name"])
        if source in hidden or visible in hidden:
            continue
        if available and source not in available:
            continue
        parts.append(f"{_quote_identifier(source)} AS {_quote_identifier(visible)}")

    for added in overlay.get("added_columns") or []:
        if not isinstance(added, dict) or not added.get("name"):
            continue
        name = str(added["name"])
        if name in hidden:
            continue
        typ = str(added.get("type") or "VARCHAR")
        if available and name in available:
            parts.append(f"{_quote_identifier(name)} AS {_quote_identifier(name)}")
        else:
            parts.append(f"CAST({_sql_literal(added.get('default'))} AS {typ}) AS {_quote_identifier(name)}")
    return ", ".join(parts) if parts else "*"


def _storage_uri(path: str, bucket: str) -> str:
    p = str(path)
    if p.startswith("gs://") or p.startswith("/") or ":\\" in p:
        return p
    return f"gs://{bucket}/{p.lstrip('/')}"


def _read_parquet_expr(paths: list[str], bucket: str, sql_literal: Callable[[str], str]) -> str | None:
    uris = [_storage_uri(path, bucket) for path in paths if path]
    if not uris:
        return None
    if len(uris) == 1:
        return f"read_parquet('{sql_literal(uris[0])}')"
    values = ", ".join(f"'{sql_literal(uri)}'" for uri in uris)
    return f"read_parquet([{values}], union_by_name=true)"


def _select_with_geometry_crs(source: str, geometry_column: str | None, geometry_crs: str | None) -> str:
    if not geometry_column or not geometry_crs:
        return f"SELECT * FROM {source}"
    geom = _quote_identifier(geometry_column)
    crs = str(geometry_crs).replace("'", "''")
    return f"SELECT * EXCLUDE ({geom}), st_setcrs({geom}, '{crs}') AS {geom} FROM {source}"


def build_delta_overlay_sql(
    *,
    base_sql: str,
    delta_layer: dict[str, Any] | None,
    bucket: str,
    sql_literal: Callable[[str], str],
    geometry_column: str | None = None,
    geometry_crs: str | None = None,
) -> str:
    delta = normalize_delta_layer_metadata(delta_layer)
    if not delta.get("enabled"):
        return base_sql

    paths = delta.get("paths") or {}
    update_expr = _read_parquet_expr(_as_path_list(paths.get("updates")), bucket, sql_literal)
    delete_expr = _read_parquet_expr(_as_path_list(paths.get("deletes")), bucket, sql_literal)
    insert_expr = _read_parquet_expr(_as_path_list(paths.get("inserts")), bucket, sql_literal)
    if not any([update_expr, delete_expr, insert_expr]) and not (delta.get("schema_overlay") or {}).get("added_columns"):
        return base_sql

    fid = _quote_identifier(delta.get("fid_column") or FID_COLUMN)
    edit_seq = '_griidai_edit_seq'
    ctes = [f"_base_raw AS ({base_sql})"]

    base_source = "_base_raw"
    added_cols = (delta.get("schema_overlay") or {}).get("added_columns") or []
    if added_cols:
        defaults = ", ".join(
            f"CAST({_sql_literal(item.get('default'))} AS {str(item.get('type') or 'VARCHAR')}) AS {_quote_identifier(item.get('name'))}"
            for item in added_cols
            if isinstance(item, dict) and item.get("name")
        )
        ctes.append(f"_base AS (SELECT *, {defaults} FROM _base_raw)")
        base_source = "_base"

    stale_conditions: list[str] = []
    union_sources = [f"SELECT * FROM {base_source}"]

    if update_expr:
        ctes.append(f"_updates_raw AS ({_select_with_geometry_crs(update_expr, geometry_column, geometry_crs)})")
        ctes.append(
            f"_updates AS (SELECT * EXCLUDE (rn) FROM (SELECT *, ROW_NUMBER() OVER "
            f"(PARTITION BY {fid} ORDER BY {edit_seq} DESC) AS rn FROM _updates_raw) WHERE rn = 1)"
        )
        stale_conditions.append(f"CAST({fid} AS VARCHAR) NOT IN (SELECT CAST({fid} AS VARCHAR) FROM _updates)")
        union_sources.append("SELECT * FROM _updates")

    if delete_expr:
        ctes.append(f"_deletes AS (SELECT DISTINCT CAST({fid} AS VARCHAR) AS _fid FROM {delete_expr})")
        stale_conditions.append(f"CAST({fid} AS VARCHAR) NOT IN (SELECT _fid FROM _deletes)")

    if stale_conditions:
        union_sources[0] = f"SELECT * FROM {base_source} WHERE {' AND '.join(stale_conditions)}"

    if insert_expr:
        union_sources.append(_select_with_geometry_crs(insert_expr, geometry_column, geometry_crs))

    return f"WITH {', '.join(ctes)} " + " UNION ALL BY NAME ".join(union_sources)
