"""Canonical tabular metadata helpers."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

from app.services.duckdb_service import duckdb_service
from app.utils.schema import normalize_schema_types


def _resolve_tabular_probe_path(file_path: Path | str) -> tuple[str, str, str | None]:
    """Normalize cloud tabular paths to the identifier used by the active reader."""
    path_str_raw = str(file_path)
    is_cloud = path_str_raw.startswith("/vsigs/")
    gcs_path = None
    bucket = None
    key = None
    if is_cloud:
        gcs_path = path_str_raw[len("/vsigs/"):]
        if "/" not in gcs_path:
            raise ValueError(f"Invalid GCS path: {path_str_raw}")
        bucket, key = gcs_path.split("/", 1)

    file_path = Path(path_str_raw)
    path_str = str(file_path)
    if is_cloud and bucket and key:
        from app.services.storage.factory import get_storage_provider
        storage = get_storage_provider()
        path_str = storage.get_path_identifier(bucket, key)

    return path_str, file_path.suffix.lower(), gcs_path


def extract_tabular_metadata(file_path: Path | str) -> Dict[str, Any]:
    """Extract metadata from tabular files (CSV, Parquet)."""
    # Tabular extraction can read cloud CSV/TSV directly via DuckDB.
    path_str, ext, gcs_path = _resolve_tabular_probe_path(file_path)
    file_path = Path(str(file_path))
    is_cloud = str(file_path).startswith("/vsigs/")

    results = {
        "feature_count": 0,
        "schema": {},
    }

    try:
        if ext in [".csv", ".tsv"]:
            con = duckdb_service.get_connection()
            # Parameterized queries prevent SQL injection via crafted filenames
            results["feature_count"] = con.execute("SELECT COUNT(*) FROM read_csv_auto(?)", [path_str]).fetchone()[0]
            schema_df = con.execute("SELECT * FROM read_csv_auto(?) LIMIT 0", [path_str]).df()
            results["schema"] = normalize_schema_types(
                [{"name": col, "type": str(dtype)} for col, dtype in zip(schema_df.columns, schema_df.dtypes, strict=False)]
            )

        elif ext == ".parquet":
            if is_cloud:
                import pyarrow.fs as pafs
                import pyarrow.parquet as pq
                filesystem = pafs.GcsFileSystem()
                pf = pq.ParquetFile(gcs_path, filesystem=filesystem)
                results["feature_count"] = pf.metadata.num_rows
                schema = pf.schema_arrow
                results["schema"] = normalize_schema_types([{"name": field.name, "type": str(field.type)} for field in schema])
            else:
                con = duckdb_service.get_connection()
                results["feature_count"] = con.execute("SELECT COUNT(*) FROM parquet_scan(?)", [path_str]).fetchone()[0]
                schema_df = con.execute("SELECT * FROM parquet_scan(?) LIMIT 0", [path_str]).df()
                results["schema"] = normalize_schema_types(
                [{"name": col, "type": str(dtype)} for col, dtype in zip(schema_df.columns, schema_df.dtypes, strict=False)]
            )

        return results
    except Exception as e:
        return {**results, "error": str(e)}
