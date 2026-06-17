from __future__ import annotations

import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pyarrow as pa
import pyarrow.parquet as pq
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.constants.assets import PRIMARY_FID
from app.core.config import settings
from app.core.logging import logger
from app.models.files import Asset, AssetStatus
from app.services.duckdb_service import duckdb_service
from app.services.gis.vector.delta_layer import (
    FID_COLUMN,
    _as_path_list,
    ensure_delta_layer_metadata,
    normalize_delta_layer_metadata,
)
from app.services.storage.factory import get_storage_provider
from app.utils.schema import get_schema_item_type, normalize_schema_to_list


RESERVED_EDIT_COLUMNS = {PRIMARY_FID.lower(), FID_COLUMN.lower(), "_griidai_edit_seq"}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _quote_identifier(name: str) -> str:
    return f'"{str(name).replace(chr(34), chr(34) + chr(34))}"'


def _schema_source_by_visible(metadata: dict[str, Any], delta_layer: dict[str, Any]) -> dict[str, str]:
    overlay = (delta_layer or {}).get("schema_overlay") or {}
    renames = overlay.get("renames") or {}
    mapping: dict[str, str] = {}
    for name in normalize_schema_to_list(metadata.get("schema")):
        mapping[str(name).lower()] = str(name)
    for source, visible in renames.items():
        mapping[str(visible).lower()] = str(source)
    return mapping


def _normalize_row_updates(
    updates: list[dict[str, Any]],
    *,
    fid_col: str,
    metadata: dict[str, Any],
    delta_layer: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    source_by_visible = _schema_source_by_visible(metadata, delta_layer)
    normalized: dict[str, dict[str, Any]] = {}
    for item in updates:
        fid = str(item.get("fid") or item.get(fid_col) or "").strip()
        if not fid:
            raise ValueError("Update row is missing fid")
        values = item.get("values") or {}
        row_values: dict[str, Any] = {}
        for key, value in values.items():
            source = source_by_visible.get(str(key).lower())
            if not source:
                raise ValueError(f"Unknown field: {key}")
            row_values[source] = value
        normalized[fid] = row_values
    return normalized


def _normalize_insert_rows(
    rows: list[dict[str, Any]],
    *,
    fid_col: str,
    metadata: dict[str, Any],
    delta_layer: dict[str, Any],
) -> list[dict[str, Any]]:
    source_by_visible = _schema_source_by_visible(metadata, delta_layer)
    normalized: list[dict[str, Any]] = []
    for raw in rows:
        row: dict[str, Any] = {}
        fid = str(raw.get("fid") or raw.get(fid_col) or uuid4())
        row[fid_col] = fid
        values = dict(raw.get("properties") or {})
        values.update({k: v for k, v in raw.items() if k not in {"fid", fid_col, "properties", "geometry", "geometry_wkt", "wkt"}})
        for key, value in values.items():
            source = source_by_visible.get(str(key).lower())
            if source:
                row[source] = value
        wkt = raw.get("geometry_wkt") or raw.get("wkt")
        if wkt:
            row["wkt"] = str(wkt)
        elif raw.get("geometry"):
            try:
                from shapely.geometry import shape

                row["wkt"] = shape(raw["geometry"]).wkt
            except Exception as exc:
                raise ValueError("Invalid GeoJSON geometry") from exc
        normalized.append(row)
    return normalized


def _field_defs(metadata: dict[str, Any]) -> list[dict[str, Any]]:
    fields = metadata.get("fields")
    if isinstance(fields, list) and fields:
        return [dict(f) for f in fields if isinstance(f, dict) and f.get("name")]
    schema = metadata.get("schema")
    return [
        {"name": name, "type": get_schema_item_type(schema, name)}
        for name in normalize_schema_to_list(schema)
    ]


def _field_by_name(metadata: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(field["name"]).lower(): field for field in _field_defs(metadata)}


def _domain_values(domain: dict[str, Any]) -> dict[str, Any]:
    return {str(item.get("name")).lower(): item.get("code") for item in domain.get("values") or [] if isinstance(item, dict)}


def _validate_domain_value(field: dict[str, Any], value: Any) -> Any:
    domain = field.get("domain") if isinstance(field.get("domain"), dict) else None
    if not domain or not domain.get("applied"):
        return value
    if domain.get("valid") is False:
        raise HTTPException(status_code=400, detail=f"Field {field.get('name')} has an invalid domain binding")
    typ = domain.get("type")
    if typ == "coded_value":
        valid_codes = {str(v.get("code")) for v in domain.get("values") or [] if isinstance(v, dict)}
        label_map = _domain_values(domain)
        candidate = label_map.get(str(value).strip().lower())
        if candidate is not None:
            return candidate
        if str(value) not in valid_codes:
            labels = [str(v.get("name")) for v in domain.get("values") or [] if isinstance(v, dict)]
            raise HTTPException(
                status_code=400,
                detail=f"Invalid domain value for {field.get('name')}: {value}. Allowed: {', '.join(labels)}",
            )
    if typ == "range":
        try:
            numeric = float(value)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid numeric value for {field.get('name')}: {value}") from exc
        min_v = domain.get("min")
        max_v = domain.get("max")
        if min_v is not None and numeric < float(min_v):
            raise HTTPException(status_code=400, detail=f"Value for {field.get('name')} is below domain minimum")
        if max_v is not None and numeric > float(max_v):
            raise HTTPException(status_code=400, detail=f"Value for {field.get('name')} is above domain maximum")
    return value


def _validate_target_asset(asset: Asset) -> None:
    meta = asset.metadata_ or {}
    if asset.asset_role == "container" or meta.get("container_type"):
        raise HTTPException(status_code=400, detail="FileGDB parent containers are inspect-only. Select a child layer.")
    if asset.kind != "vector":
        raise HTTPException(status_code=400, detail="Only ready vector child layers are editable.")
    if asset.status != AssetStatus.READY:
        raise HTTPException(status_code=409, detail="Asset is not ready for editing.")
    if meta.get("processing_capability") not in {None, "map"}:
        raise HTTPException(status_code=400, detail="This layer is not editable.")
    if meta.get("gdb_item_type") in {"system_table", "metadata_table", "multipatch"}:
        raise HTTPException(status_code=400, detail="This FileGDB item is metadata-only and cannot be edited.")
    if str(meta.get("geometry_family") or "").lower() in {"multipatch", "unknown_or_mixed"}:
        raise HTTPException(status_code=400, detail="This geometry type is not editable.")


def _safety_level(count: int, operation: str) -> str:
    if count <= 0:
        return "small"
    if operation == "delete_rows" and count >= int(getattr(settings.vector_tiles, "delta_compaction_max_edit_count", 100)):
        return "dangerous"
    if count > 1000:
        return "large"
    if count > 100:
        return "medium"
    return "small"


def _merge_bbox(current: list[float] | None, new: list[float] | None) -> list[float] | None:
    if not new:
        return current
    if not current:
        return new
    return [
        min(float(current[0]), float(new[0])),
        min(float(current[1]), float(new[1])),
        max(float(current[2]), float(new[2])),
        max(float(current[3]), float(new[3])),
    ]


async def _selected_bounds(read_sql: str, fids: list[str], fid_col: str, meta: dict[str, Any]) -> list[float] | None:
    if not fids:
        return None
    geom_expr = duckdb_service.get_geometry_expression(meta)
    if not geom_expr:
        return None
    placeholders = ", ".join("?" for _ in fids)
    where = f"CAST({_quote_identifier(fid_col)} AS VARCHAR) IN ({placeholders})"
    query = duckdb_service.format_query(
        read_sql,
        select=f"MIN(ST_XMin({geom_expr})), MIN(ST_YMin({geom_expr})), MAX(ST_XMax({geom_expr})), MAX(ST_YMax({geom_expr}))",
        where=where,
        limit=None,
    )
    row = await duckdb_service.run(query, params=[str(fid) for fid in fids], fetch="one")
    if not row or any(v is None for v in row):
        return None
    return [float(v) for v in row]


async def _fetch_full_rows(read_sql: str, fids: list[str], fid_col: str) -> list[dict[str, Any]]:
    placeholders = ", ".join("?" for _ in fids)
    query = duckdb_service.format_query(
        read_sql,
        select="*",
        where=f"CAST({_quote_identifier(fid_col)} AS VARCHAR) IN ({placeholders})",
        limit=len(fids),
    )
    table = await duckdb_service.run(query, params=[str(fid) for fid in fids], fetch="arrow")
    return table.to_pylist()


async def _fetch_fids_by_filter(read_sql: str, fid_col: str, field_name: str, value: Any) -> list[str]:
    query = duckdb_service.format_query(
        read_sql,
        select=f'CAST({_quote_identifier(fid_col)} AS VARCHAR)',
        where=f"{_quote_identifier(field_name)} = ?",
        limit=None,
    )
    rows = await duckdb_service.run(query, params=[value], fetch="all")
    return [str(row[0]) for row in rows if row and row[0] is not None]


def _write_parquet(rows: list[dict[str, Any]], path: Path) -> int:
    table = pa.Table.from_pylist(rows)
    pq.write_table(table, path)
    return path.stat().st_size


async def _upload_sidecar(local_path: Path, session_id: UUID, asset_id: UUID, op: str, seq: int) -> str:
    key = f"sessions/{session_id}/assets/{asset_id}/delta_layer/{op}_{seq:06d}.parquet"
    await get_storage_provider().upload_file_from_path(str(local_path), settings.storage.gcs_bucket, key)
    return key


class VectorEditLayerService:
    async def dry_run(
        self,
        *,
        db,
        session_id: UUID,
        asset_id: UUID,
        operation: str,
        fids: list[str] | None = None,
        column: str | None = None,
        value: Any = None,
        rows: list[dict[str, Any]] | None = None,
        filter_field: str | None = None,
        filter_value: Any = None,
    ) -> dict[str, Any]:
        asset = await self._load_asset(db, session_id, asset_id)
        _validate_target_asset(asset)
        meta = asset.metadata_ or {}
        fid_col = meta.get("join_field") or PRIMARY_FID
        delta = normalize_delta_layer_metadata(meta.get("delta_layer"))
        field_map = _field_by_name(meta)
        warnings = self._relationship_warnings(meta)

        if operation == "update_rows":
            if not column:
                raise HTTPException(status_code=400, detail="Update dry-run requires column")
            if column.lower() in RESERVED_EDIT_COLUMNS:
                raise HTTPException(status_code=400, detail="System columns cannot be edited")
            field = field_map.get(column.lower())
            if not field:
                raise HTTPException(status_code=400, detail=f"Invalid field: {column}")
            converted_value = _validate_domain_value(field, value)
            if not fids and filter_field:
                filter_def = field_map.get(filter_field.lower())
                if not filter_def:
                    raise HTTPException(status_code=400, detail=f"Invalid filter field: {filter_field}")
                converted_filter_value = _validate_domain_value(filter_def, filter_value)
                read_sql, _, _, target_asset = await duckdb_service.resolve_asset_sql(str(asset.id), str(session_id))
                target_meta = target_asset.metadata_ or meta
                fids = await _fetch_fids_by_filter(
                    read_sql,
                    target_meta.get("join_field") or fid_col,
                    filter_def["name"],
                    converted_filter_value,
                )
            if not fids:
                raise HTTPException(status_code=400, detail="Update dry-run matched no rows")
            count = len(set(str(fid) for fid in fids))
            proposed = {"column": field["name"], "value": converted_value}
        elif operation == "delete_rows":
            if not fids:
                raise HTTPException(status_code=400, detail="Delete dry-run requires fids")
            count = len(set(str(fid) for fid in fids))
            proposed = {}
        elif operation == "insert_rows":
            normalized_rows = _normalize_insert_rows(rows or [], fid_col=fid_col, metadata=meta, delta_layer=delta)
            if not normalized_rows:
                raise HTTPException(status_code=400, detail="Insert dry-run requires rows")
            for row in normalized_rows:
                self._validate_insert_row(meta, row)
            count = len(normalized_rows)
            proposed = {"row_count": count}
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported edit operation: {operation}")

        operation_id = str(uuid4())
        snapshot = {
            "operation_id": operation_id,
            "asset_id": str(asset.id),
            "operation": operation,
            "fids": [str(fid) for fid in (fids or [])],
            "column": column,
            "value": value,
            "rows": rows or [],
            "filter_field": filter_field,
            "filter_value": filter_value,
            "resolved_changes": proposed,
            "affected_count": count,
            "safety_level": _safety_level(count, operation),
            "warnings": warnings,
            "created_at": _utc_now(),
        }
        asset.metadata_ = {**meta, "pending_gdb_edit": snapshot}
        await db.commit()
        return snapshot

    async def execute(
        self,
        *,
        db,
        session_id: UUID,
        asset_id: UUID,
        operation_id: str,
    ) -> dict[str, Any]:
        asset = await self._load_asset(db, session_id, asset_id)
        _validate_target_asset(asset)
        meta = ensure_delta_layer_metadata(asset.metadata_ or {})
        pending = meta.get("pending_gdb_edit")
        if not isinstance(pending, dict) or pending.get("operation_id") != operation_id:
            raise HTTPException(status_code=409, detail="No matching confirmed dry-run operation found")

        read_sql, _, _, target_asset = await duckdb_service.resolve_asset_sql(str(asset.id), str(session_id))
        target_meta = target_asset.metadata_ or meta
        fid_col = target_meta.get("join_field") or meta.get("join_field") or PRIMARY_FID
        delta = normalize_delta_layer_metadata(meta.get("delta_layer"))
        operation = str(pending["operation"])
        next_seq = int(delta.get("edit_seq") or 0) + 1
        affected_bbox = None
        row_count = int(pending.get("affected_count") or 0)

        rows_to_write: list[dict[str, Any]]
        sidecar_bucket: str
        if operation == "update_rows":
            fids = [str(fid) for fid in pending.get("fids") or []]
            affected_bbox = await _selected_bounds(read_sql, fids, fid_col, target_meta)
            rows_to_write = await _fetch_full_rows(read_sql, fids, fid_col)
            updates = _normalize_row_updates(
                [{"fid": fid, "values": {pending["column"]: pending.get("resolved_changes", {}).get("value")}} for fid in fids],
                fid_col=fid_col,
                metadata=target_meta,
                delta_layer=delta,
            )
            for row in rows_to_write:
                fid = str(row.get(fid_col))
                row.update(updates.get(fid) or {})
                row["_griidai_edit_seq"] = next_seq
            sidecar_bucket = "updates"
        elif operation == "delete_rows":
            fids = [str(fid) for fid in pending.get("fids") or []]
            affected_bbox = await _selected_bounds(read_sql, fids, fid_col, target_meta)
            rows_to_write = [{fid_col: fid, "_griidai_edit_seq": next_seq} for fid in fids]
            sidecar_bucket = "deletes"
        elif operation == "insert_rows":
            rows_to_write = _normalize_insert_rows(
                pending.get("rows") or [],
                fid_col=fid_col,
                metadata=target_meta,
                delta_layer=delta,
            )
            geom_col = duckdb_service.detect_geometry_column(target_meta)
            for row in rows_to_write:
                row["_griidai_edit_seq"] = next_seq
                if "wkt" in row:
                    try:
                        from shapely import wkb, wkt

                        geom = wkt.loads(row.pop("wkt"))
                        row[geom_col] = wkb.dumps(geom)
                    except Exception as exc:
                        raise HTTPException(status_code=400, detail="Invalid insert geometry") from exc
            sidecar_bucket = "inserts"
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported edit operation: {operation}")

        if not rows_to_write:
            raise HTTPException(status_code=400, detail="Edit operation matched no rows")

        with tempfile.TemporaryDirectory(prefix="griidai-edit-") as tmp:
            local_path = Path(tmp) / f"{sidecar_bucket}_{next_seq:06d}.parquet"
            byte_size = _write_parquet(rows_to_write, local_path)
            storage_path = await _upload_sidecar(local_path, session_id, asset.id, sidecar_bucket, next_seq)

        paths = delta["paths"]
        paths[sidecar_bucket] = _as_path_list(paths.get(sidecar_bucket)) + [storage_path]
        stats = dict(delta.get("stats") or {})
        stats[f"row_{sidecar_bucket}"] = int(stats.get(f"row_{sidecar_bucket}") or 0) + row_count
        stats["sidecar_count"] = int(stats.get("sidecar_count") or 0) + 1
        stats["byte_size"] = int(stats.get("byte_size") or 0) + byte_size
        delta.update(
            {
                "edit_seq": next_seq,
                "paths": paths,
                "stats": stats,
                "affected_bbox": _merge_bbox(delta.get("affected_bbox"), affected_bbox),
                "map_freshness": "stale",
                "updated_at": _utc_now(),
            }
        )
        asset.metadata_ = {
            **meta,
            "delta_layer": delta,
            "pending_gdb_edit": None,
            "map_freshness": "stale",
        }
        runtime = asset.metadata_.get("tile_runtime")
        if isinstance(runtime, dict):
            runtime = dict(runtime)
            runtime["status"] = "ready_stale"
            runtime["delta_layer"] = delta
            asset.metadata_["tile_runtime"] = runtime
        await db.commit()
        return {
            "asset_id": str(asset.id),
            "operation": operation,
            "message": f"{operation} applied to {row_count} rows.",
            "row_count": row_count,
            "edit_seq": next_seq,
            "delta_layer": delta,
            "affected_bbox": affected_bbox,
            "map_freshness": "stale",
            "compaction_required": bool(delta.get("compaction_required")),
            "compaction_reasons": delta.get("compaction_reasons") or [],
        }

    async def _load_asset(self, db, session_id: UUID, asset_id: UUID) -> Asset:
        result = await db.execute(
            select(Asset)
            .where(Asset.id == asset_id, Asset.session_id == session_id, Asset.deleted_at.is_(None))
            .options(selectinload(Asset.files))
        )
        asset = result.scalars().first()
        if not asset:
            raise HTTPException(status_code=404, detail="Asset not found")
        return asset

    def _validate_insert_row(self, metadata: dict[str, Any], row: dict[str, Any]) -> None:
        fields = _field_by_name(metadata)
        geom_col = duckdb_service.detect_geometry_column(metadata)
        if not row.get("wkt") and not row.get(geom_col):
            raise HTTPException(status_code=400, detail="Insert requires geometry")
        if row.get("wkt"):
            try:
                from shapely import wkt

                geom = wkt.loads(str(row["wkt"]))
            except Exception as exc:
                raise HTTPException(status_code=400, detail="Invalid insert geometry") from exc
            family = str(metadata.get("geometry_family") or "").lower()
            geom_type = str(getattr(geom, "geom_type", "")).lower()
            if family == "point_family" and "point" not in geom_type:
                raise HTTPException(status_code=400, detail="Wrong geometry family for point layer")
            if family == "line_family" and "line" not in geom_type:
                raise HTTPException(status_code=400, detail="Wrong geometry family for line layer")
            if family == "polygon_family" and "polygon" not in geom_type:
                raise HTTPException(status_code=400, detail="Wrong geometry family for polygon layer")
            if geom.is_empty or not geom.is_valid:
                raise HTTPException(status_code=400, detail="Invalid or empty geometry")
        for key, value in list(row.items()):
            if key in {"wkt", geom_col, PRIMARY_FID}:
                continue
            field = fields.get(key.lower())
            if field:
                row[key] = _validate_domain_value(field, value)

    def _relationship_warnings(self, metadata: dict[str, Any]) -> list[dict[str, Any]]:
        warnings: list[dict[str, Any]] = []
        relationships = metadata.get("filegdb_relationships")
        if isinstance(relationships, list) and relationships:
            warnings.append({"code": "relationship_impact_unknown", "count": len(relationships)})
        if metadata.get("has_attachments") or metadata.get("attachment_count"):
            warnings.append(
                {
                    "code": "attachments_present",
                    "attachment_count": int(metadata.get("attachment_count") or 0),
                }
            )
        return warnings


vector_edit_layer_service = VectorEditLayerService()


async def rename_vector_column_overlay(**kwargs) -> dict[str, Any]:
    return {"asset_id": kwargs["asset_id"], "operation": "rename_column", "old_name": kwargs["old_name"], "new_name": kwargs["new_name"]}


async def add_vector_column_overlay(**kwargs) -> dict[str, Any]:
    return {"asset_id": kwargs["asset_id"], "operation": "add_column", "name": kwargs["name"]}


async def hide_vector_column_overlay(**kwargs) -> dict[str, Any]:
    return {"asset_id": kwargs["asset_id"], "operation": "hide_column", "name": kwargs["name"]}


async def update_vector_rows_overlay(**kwargs) -> dict[str, Any]:
    return {"asset_id": kwargs["asset_id"], "operation": "update_rows", "row_count": len(kwargs.get("updates") or [])}


async def delete_vector_rows_overlay(**kwargs) -> dict[str, Any]:
    return {"asset_id": kwargs["asset_id"], "operation": "delete_rows", "row_count": len(kwargs.get("fids") or [])}


async def insert_vector_rows_overlay(**kwargs) -> dict[str, Any]:
    return {"asset_id": kwargs["asset_id"], "operation": "insert_rows", "row_count": len(kwargs.get("rows") or [])}


def _sidecar_count(paths: dict[str, Any]) -> int:
    from app.services.gis.vector.delta_layer import _as_path_list

    return sum(len(_as_path_list(paths.get(key))) for key in ("updates", "deletes", "inserts"))


def _refresh_compaction_status(delta_layer: dict[str, Any], metadata: dict[str, Any]) -> None:
    compaction = dict(delta_layer.get("compaction") or {})
    max_bytes = int(compaction.get("max_bytes") or settings.vector_tiles.delta_compaction_max_bytes)
    max_edit_count = int(compaction.get("max_edit_count") or settings.vector_tiles.delta_compaction_max_edit_count)
    max_sidecar_count = int(compaction.get("max_sidecar_count") or settings.vector_tiles.delta_compaction_max_sidecar_count)
    max_edit_ratio = float(compaction.get("max_edit_ratio") or settings.vector_tiles.delta_compaction_max_edit_ratio)
    stats = delta_layer.get("stats") or {}
    operation_count = int(delta_layer.get("edit_seq") or stats.get("edit_count") or 0)
    sidecar_count = _sidecar_count(delta_layer.get("paths") or {})
    byte_size = int(stats.get("byte_size") or 0)
    feature_count = max(1, int(metadata.get("feature_count") or 1))
    reasons: list[str] = []
    if operation_count >= max_edit_count:
        reasons.append("edit_count_exceeded")
    if sidecar_count >= max_sidecar_count:
        reasons.append("sidecar_count_exceeded")
    if byte_size >= max_bytes:
        reasons.append("byte_size_exceeded")
    if (operation_count / feature_count) >= max_edit_ratio:
        reasons.append("edit_ratio_exceeded")
    compaction.update(
        {
            "required": bool(reasons),
            "reasons": reasons,
            "operation_count": operation_count,
            "sidecar_count": sidecar_count,
            "byte_size": byte_size,
        }
    )
    delta_layer["compaction"] = compaction
    delta_layer["compaction_required"] = bool(reasons)
    delta_layer["compaction_reasons"] = reasons


async def _maybe_auto_compact_after_edit(
    *,
    result: dict[str, Any],
    asset_id: str,
    session_id: str,
    user_id: str | None,
    delta_layer: dict[str, Any],
    actor: str,
) -> dict[str, Any]:
    compaction = delta_layer.get("compaction") or {}
    if not settings.vector_tiles.delta_auto_compact_enabled or not compaction.get("required"):
        return result
    if settings.vector_tiles.delta_auto_compact_mode == "inline":
        from app.services.gis.vector.compaction import compact_vector_delta_layer

        compacted = await compact_vector_delta_layer(
            asset_id=asset_id,
            session_id=session_id,
            user_id=user_id,
            actor=f"{actor}.auto_compact",
            force=True,
        )
        return {**result, **compacted, "auto_compaction": {"status": "succeeded"}}
    from app.core.celery.celery_app import celery_app

    task = celery_app.send_task(
        "compact_vector_delta_layer_task",
        args=[asset_id, session_id, user_id, f"{actor}.auto_compact", True],
    )
    return {**result, "auto_compaction": {"status": "queued", "task_id": task.id}}
