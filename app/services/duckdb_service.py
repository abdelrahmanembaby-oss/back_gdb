import asyncio
import concurrent.futures
import contextlib
import contextvars
import duckdb
import hashlib
import threading
import os
import time
import uuid
from pathlib import Path
from typing import Optional, TYPE_CHECKING
from uuid import UUID
from app.core.logging import logger
from app.core.config import settings

if TYPE_CHECKING:
    import pandas as pd
    import pyarrow as pa

# Holds a task-scoped connection when set (Celery path).
# None means fall back to thread-local cache (FastAPI path).
_task_connection: contextvars.ContextVar[Optional[duckdb.DuckDBPyConnection]] = (
    contextvars.ContextVar("duckdb_task_connection", default=None)
)


class DuckDBService:
    """Thread-safe DuckDB service with per-thread connections and cache_httpfs."""

    def __init__(self):
        self._connections: dict = {}
        self._lock = threading.RLock()
        self._extensions_installed = False
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="duckdb")
        self._pid = os.getpid()
        self._gcs_token_lock = threading.RLock()
        self._gcs_bearer_token: Optional[str] = None
        self._gcs_bearer_token_expires_at = 0.0
        self._asset_file_locks: dict[str, asyncio.Lock] = {}

    def reset_connections(self, reason: str | None = None) -> None:
        """Close and clear cached connections (safe to call across forks)."""
        with self._lock:
            if self._connections:
                logger.warning(f"DuckDB: Resetting cached connections{f' ({reason})' if reason else ''}.")
            for con in self._connections.values():
                try:
                    con.close()
                except Exception:
                    pass
            self._connections.clear()

    # -------------------------------------------------------------------------
    # Connection management
    # -------------------------------------------------------------------------

    def _install_extensions(self, con: duckdb.DuckDBPyConnection):
        """Install extensions locally (in prod they are pre-baked into the image)."""
        if self._extensions_installed:
            return
        with self._lock:
            if not self._extensions_installed:
                logger.info("Installing DuckDB extensions (spatial, cache_httpfs)")
                try:
                    con.execute("INSTALL spatial;")
                    con.execute("INSTALL cache_httpfs FROM community;")
                    self._extensions_installed = True
                except Exception as e:
                    logger.error(f"Failed to install DuckDB extensions: {e}")

    @staticmethod
    def _sql_literal(value: str) -> str:
        """Return a SQL string literal for DuckDB statements built from trusted config."""
        return value.replace("'", "''")

    @staticmethod
    def _is_gcs_auth_error(exc: Exception) -> bool:
        message = str(exc).lower()
        return (
            "gcs authentication failed" in message
            or "authentication failure" in message
            or "no credentials provided" in message
            or "accessdenied" in message
            or "403 forbidden" in message
        )

    def _get_gcs_bearer_token(self) -> str | None:
        """Return a cached GCS OAuth token, refreshing only when it is near expiry."""
        now = time.time()
        with self._gcs_token_lock:
            if self._gcs_bearer_token and self._gcs_bearer_token_expires_at - 300 > now:
                return self._gcs_bearer_token

            from app.services.storage.gcs_auth import configure_gcs_auth
            from google.auth import default as google_auth_default
            from google.auth.transport.requests import Request as GoogleAuthRequest

            configure_gcs_auth()
            credentials, _ = google_auth_default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
            if not credentials.valid:
                credentials.refresh(GoogleAuthRequest())
            token = getattr(credentials, "token", None)
            if not token:
                return None

            expiry = getattr(credentials, "expiry", None)
            expires_at = expiry.timestamp() if expiry else now + 3000
            self._gcs_bearer_token = token
            self._gcs_bearer_token_expires_at = expires_at
            return token

    def _create_gcs_secret_from_adc(self, con: duckdb.DuckDBPyConnection) -> bool:
        """Configure DuckDB GCS reads from the same ADC/service account used by the app."""
        try:
            token = self._get_gcs_bearer_token()
            if not token:
                logger.warning("DuckDB: ADC credentials did not provide a bearer token for GCS reads.")
                return False

            safe_token = self._sql_literal(token)
            con.execute("DROP SECRET IF EXISTS secret_gcs;")
            con.execute(f"CREATE SECRET secret_gcs (TYPE gcs, bearer_token '{safe_token}');")
            logger.info("DuckDB: Using GCS OAuth bearer authentication via application credentials.")
            return True
        except Exception as e:
            logger.warning(f"DuckDB: Could not configure GCS OAuth authentication: {e}")
            return False

    def _setup_connection(self, con: duckdb.DuckDBPyConnection) -> None:
        """Apply extension loads, GCS credentials, and runtime settings to a fresh connection."""
        from pathlib import Path as _Path

        baked_dir = _Path("/opt/duckdb_extensions")
        if baked_dir.exists():
            logger.debug(f"DuckDB: Using pre-baked extensions from {baked_dir}")
            con.execute(f"SET extension_directory = '{baked_dir}';")
        else:
            local_dir = _Path.home() / ".duckdb" / "extensions"
            local_dir.mkdir(parents=True, exist_ok=True)
            logger.debug(f"DuckDB: Using local extensions from {local_dir}")
            con.execute(f"SET extension_directory = '{local_dir}';")
            self._install_extensions(con)

        _hmac_access = getattr(settings.storage, "gcs_hmac_access_key", None)
        _hmac_secret = getattr(settings.storage, "gcs_hmac_secret_key", None)

        try:
            con.execute("LOAD spatial;")
            con.execute("LOAD cache_httpfs;")
            con.execute("SET geometry_always_xy = true;")
            logger.debug("DuckDB: Spatial extension and geometry_always_xy configured.")
            if _hmac_access and _hmac_secret:
                logger.info("DuckDB: Using GCS HMAC authentication via cache_httpfs")
                safe_key_id = self._sql_literal(_hmac_access)
                safe_secret = self._sql_literal(_hmac_secret)
                con.execute("DROP SECRET IF EXISTS secret_gcs;")
                con.execute(
                    f"CREATE SECRET secret_gcs (TYPE gcs, key_id '{safe_key_id}', secret '{safe_secret}');"
                )
            elif not self._create_gcs_secret_from_adc(con):
                logger.info(
                    "DuckDB: No GCS credentials configured for gs:// reads; "
                    "signed HTTPS tile-runtime URLs remain supported."
                )
        except Exception as e:
            logger.warning(f"DuckDB: Extension load failed: {e}")

        cpu_count = os.cpu_count() or 2
        con.execute(f"PRAGMA threads={min(4, max(1, cpu_count // 2))};")
        con.execute("SET http_timeout=15000;")  # must be < tile asyncio timeout (20s)
        con.execute("SET http_retries=1;")
        con.execute("SET allow_asterisks_in_http_paths = true;")

    @contextlib.contextmanager
    def task_scope(self):
        """Context manager that provides a fresh, isolated DuckDB connection for a Celery task.

        All DuckDB calls within the context (via get_connection) use this connection
        instead of the shared thread-local cache, so a failed task can never corrupt
        the connection for subsequent tasks.
        """
        con = duckdb.connect(":memory:")
        self._setup_connection(con)
        token = _task_connection.set(con)
        logger.debug("DuckDB: task_scope opened — fresh connection for this task.")
        try:
            yield con
        finally:
            _task_connection.reset(token)
            try:
                con.close()
            except Exception:
                pass
            logger.debug("DuckDB: task_scope closed — connection released.")

    def get_connection(self) -> duckdb.DuckDBPyConnection:
        """Return the active DuckDB connection.

        Priority:
        1. Task-scoped connection (Celery) — fresh per task, no shared state.
        2. Thread-local cached connection (FastAPI) — reused across async calls.
        """
        task_con = _task_connection.get()
        if task_con is not None:
            return task_con

        pid = os.getpid()
        tid = threading.get_ident()

        if pid != self._pid:
            self._pid = pid
            self.reset_connections("process changed")

        key = (pid, tid)
        if key in self._connections:
            return self._connections[key]

        with self._lock:
            if key in self._connections:
                return self._connections[key]

            con = duckdb.connect(":memory:")
            self._setup_connection(con)
            self._connections[key] = con
            return con

    # -------------------------------------------------------------------------
    # Local data-file cache for row/table preview
    # -------------------------------------------------------------------------

    @staticmethod
    def _asset_local_cache_max_bytes() -> int:
        raw_value = os.getenv("DUCKDB_ASSET_LOCAL_CACHE_MAX_BYTES", str(512 * 1024 * 1024))
        try:
            return max(0, int(raw_value))
        except ValueError:
            logger.warning("DuckDB: Invalid DUCKDB_ASSET_LOCAL_CACHE_MAX_BYTES=%r; disabling asset local cache.", raw_value)
            return 0

    @staticmethod
    def _asset_local_cache_download_timeout_seconds() -> float:
        raw_value = os.getenv("DUCKDB_ASSET_LOCAL_CACHE_DOWNLOAD_TIMEOUT_SECONDS", "300")
        try:
            return max(1.0, float(raw_value))
        except ValueError:
            logger.warning(
                "DuckDB: Invalid DUCKDB_ASSET_LOCAL_CACHE_DOWNLOAD_TIMEOUT_SECONDS=%r; using 300s.",
                raw_value,
            )
            return 300.0

    @staticmethod
    def _asset_local_cache_dir() -> Path:
        return Path(os.getenv("DUCKDB_ASSET_LOCAL_CACHE_DIR", "/tmp/griidai_duckdb_asset_cache"))

    def _asset_local_cache_path(self, primary_file) -> Path:
        storage_path = str(primary_file.storage_path)
        size_bytes = int(getattr(primary_file, "size_bytes", 0) or 0)
        cache_key = f"{storage_path}|{size_bytes}"
        digest = hashlib.sha256(cache_key.encode("utf-8")).hexdigest()
        suffix = Path(storage_path).suffix or ".data"
        return self._asset_local_cache_dir() / digest[:2] / f"{digest}{suffix}"

    @staticmethod
    def _valid_local_asset_file(path: Path, expected_size: int) -> bool:
        try:
            if not path.is_file():
                return False
            actual_size = path.stat().st_size
            if actual_size <= 0:
                return False
            return expected_size <= 0 or actual_size == expected_size
        except OSError:
            return False

    async def _resolve_local_asset_file(self, primary_file) -> Path | None:
        file_format = (getattr(primary_file, "file_format", "") or "").lower()
        if file_format not in {"geoparquet", "parquet", "csv", "tsv"}:
            return None

        storage_path = getattr(primary_file, "storage_path", None)
        if not storage_path:
            return None

        size_bytes = int(getattr(primary_file, "size_bytes", 0) or 0)
        max_bytes = self._asset_local_cache_max_bytes()
        if max_bytes <= 0 or (size_bytes > 0 and size_bytes > max_bytes):
            return None

        local_path = self._asset_local_cache_path(primary_file)
        if self._valid_local_asset_file(local_path, size_bytes):
            logger.debug(
                "duckdb_asset_local_cache_hit",
                storage_path=storage_path,
                local_path=str(local_path),
                file_size_bytes=size_bytes,
            )
            return local_path

        local_path.parent.mkdir(parents=True, exist_ok=True)
        lock = self._asset_file_locks.setdefault(str(storage_path), asyncio.Lock())
        async with lock:
            if self._valid_local_asset_file(local_path, size_bytes):
                return local_path

            tmp_path = local_path.with_suffix(f"{local_path.suffix}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
            start = time.perf_counter()
            try:
                from app.services.storage.factory import get_storage_provider

                logger.info(
                    "duckdb_asset_local_cache_download_start",
                    storage_path=storage_path,
                    destination=str(local_path),
                    file_size_bytes=size_bytes,
                )
                storage = get_storage_provider()
                await asyncio.wait_for(
                    storage.download_file_to_path(settings.storage.gcs_bucket, storage_path, str(tmp_path)),
                    timeout=self._asset_local_cache_download_timeout_seconds(),
                )
                if not self._valid_local_asset_file(tmp_path, size_bytes):
                    raise FileNotFoundError(f"Downloaded asset cache file is empty or incomplete: {storage_path}")
                os.replace(tmp_path, local_path)
                elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
                logger.info(
                    "duckdb_asset_local_cache_downloaded",
                    storage_path=storage_path,
                    local_path=str(local_path),
                    file_size_bytes=local_path.stat().st_size,
                    elapsed_ms=elapsed_ms,
                )
                return local_path
            except Exception as exc:
                logger.warning(
                    "duckdb_asset_local_cache_download_failed",
                    storage_path=storage_path,
                    error=str(exc),
                    exc_info=True,
                )
                return None
            finally:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def check_vector_tile_capabilities(self) -> dict:
        """DuckDB is kept for analysis/table preview, not live vector tiles."""
        return {"ok": False, "engine": "pmtiles", "disabled": True}

    # -------------------------------------------------------------------------
    # Core execution
    # -------------------------------------------------------------------------

    async def run(self, query: str, params=None, fetch: str = "all"):
        """Execute a query in the thread pool.

        fetch: "all" → list of tuples, "one" → single tuple,
               "df"  → pandas DataFrame, "arrow" → pyarrow Table
        """
        task_con = _task_connection.get()
        if task_con is not None:
            # In task_scope (Celery/worker path), always use the scoped connection
            # in this thread. Sending work to the shared thread pool would bypass
            # the scoped connection and may hit stale cached thread-local connections.
            cur = task_con.execute(query, params) if params else task_con.execute(query)
            if fetch == "one":
                return cur.fetchone()
            if fetch == "df":
                return cur.fetch_df()
            if fetch == "arrow":
                return cur.arrow().read_all()
            return cur.fetchall()

        _q, _p, _fetch = query, params, fetch
        loop = asyncio.get_running_loop()

        def _work():
            cur = self.get_connection().execute(_q, _p) if _p else self.get_connection().execute(_q)
            if _fetch == "one":
                return cur.fetchone()
            if _fetch == "df":
                return cur.fetch_df()
            if _fetch == "arrow":
                return cur.arrow().read_all()
            return cur.fetchall()

        try:
            return await loop.run_in_executor(self._executor, _work)
        except Exception as e:
            if not self._is_gcs_auth_error(e):
                raise
            logger.warning("DuckDB: GCS auth failed during query; refreshing connection and retrying once.")
            self.reset_connections("GCS auth refresh")
            return await loop.run_in_executor(self._executor, _work)

    async def query_to_df(self, query: str) -> "pd.DataFrame":
        return await self.run(query, fetch="df")

    async def query_to_arrow(self, query: str, params=None) -> "pa.Table":

        return await self.run(query, params=params, fetch="arrow")

    # -------------------------------------------------------------------------
    # Metadata
    # -------------------------------------------------------------------------

    @staticmethod
    def _is_geom_candidate(col: str, dtype: str) -> bool:
        dtype_upper = str(dtype or "").upper()
        if dtype_upper.startswith("GEOMETRY"):
            return True
        name = col.lower()
        if name in {"geometry", "geom", "wkb_geometry", "the_geom"}:
            return dtype_upper in {"BLOB", "VARBINARY", "BINARY", "VARCHAR", "TEXT"}
        return False

    @staticmethod
    def _detect_geom_col(schema: dict | list[dict]) -> Optional[str]:
        from app.utils.schema import normalize_schema_to_list, get_schema_item_type

        cols = normalize_schema_to_list(schema)
        # Priority 1: Explicit GEOMETRY type
        for col in cols:
            if str(get_schema_item_type(schema, col) or "").upper().startswith("GEOMETRY"):
                return col
        # Priority 2: Heuristics
        for col in cols:
            if DuckDBService._is_geom_candidate(col, str(get_schema_item_type(schema, col))):
                return col
        return None

    @staticmethod
    def _detect_geom_cols(schema: dict | list[dict]) -> list[str]:
        from app.utils.schema import normalize_schema_to_list, get_schema_item_type

        cols = normalize_schema_to_list(schema)
        return [c for c in cols if DuckDBService._is_geom_candidate(c, str(get_schema_item_type(schema, c)))]

    def _get_metadata_sync(
        self,
        sql_query: str,
        source_crs: Optional[str],
        skip_bounds: bool,
        schema_only: bool,
    ) -> dict:
        con = self.get_connection()
        schema_res = con.execute(f"DESCRIBE ({sql_query})").fetchall()

        # Original DuckDB order from DESCRIBE
        full_schema = [{"name": col[0], "type": col[1]} for col in schema_res]
        schema_dict = {col[0]: col[1] for col in schema_res}

        geom_col = self._detect_geom_col(full_schema)
        all_geom_cols = self._detect_geom_cols(full_schema)
        has_geometry = bool(geom_col)

        # GIS UX: Move geometry columns to the end of the schema array by default
        non_geom_schema = [item for item in full_schema if item["name"] not in all_geom_cols]
        geom_schema = [item for item in full_schema if item["name"] in all_geom_cols]
        ordered_schema = non_geom_schema + geom_schema

        base = {
            "schema": ordered_schema,
            "geom_col": geom_col,
            "has_geometry": has_geometry,
        }

        if schema_only:
            return base

        # Discovery internal geom expr for bounds calculation
        _local_geom_expr = self.get_geometry_expression({"schema": ordered_schema, "geom_col": geom_col})

        feature_count = None
        bounds = None
        geometry_types = []

        if geom_col:
            try:
                feature_count = con.execute(
                    f'SELECT COUNT(*) FROM ({sql_query}) WHERE "{geom_col}" IS NOT NULL'
                ).fetchone()[0]
            except Exception as e:
                logger.debug(f"DuckDB: Feature count scan failed: {e}")

            if has_geometry and not skip_bounds:
                try:
                    actual_source = source_crs or "EPSG:4326"
                    final_geom_expr = (
                        f"ST_Transform({_local_geom_expr}, '{actual_source}', 'OGC:CRS84', always_xy := true)"
                    )
                    stats = con.execute(
                        f"""
                        WITH base AS (
                            SELECT
                                TRY({final_geom_expr}) as _safeg,
                                TRY({_local_geom_expr}) as _origg
                            FROM ({sql_query})
                        )
                        SELECT
                            COUNT(*),
                            ANY_VALUE(TRY(ST_GeometryType(_origg))),
                            GREATEST(-180, MIN(ST_XMin(_safeg))),
                            GREATEST(-90, MIN(ST_YMin(_safeg))),
                            LEAST(180, MAX(ST_XMax(_safeg))),
                            LEAST(90, MAX(ST_YMax(_safeg)))
                        FROM base
                        WHERE _safeg IS NOT NULL
                    """
                    ).fetchone()

                    if stats and stats[1]:
                        feature_count = int(stats[0])
                        geometry_types = [stats[1]]
                        if all(v is not None for v in stats[2:]):
                            bounds = [float(v) for v in stats[2:]]
                            if bounds[0] == bounds[2] and bounds[1] == bounds[3]:
                                p = 0.01
                                bounds = [bounds[0] - p, bounds[1] - p, bounds[2] + p, bounds[3] + p]
                except Exception as e:
                    logger.warning(f"DuckDB: Bounds/count scan failed: {e}")

        return {**base, "feature_count": feature_count, "bounds_wgs84": bounds, "geometry_types": geometry_types}

    def get_geometry_expression(self, metadata: dict | None) -> str | None:
        """Authoritative geometry expression builder for an asset's metadata."""
        geom_col = self.detect_geometry_column(metadata)
        if not geom_col:
            return None

        meta = metadata or {}
        from app.utils.schema import get_schema_item_type

        col_type = get_schema_item_type(meta.get("schema"), geom_col)
        col_type_str = str(col_type).upper() if col_type else ""

        if "GEOMETRY" in col_type_str:
            return f'"{geom_col}"'

        if "BLOB" in col_type_str or "BINARY" in col_type_str or col_type_str in {"VARBINARY", "WKB"}:
            return f'ST_GeomFromWKB("{geom_col}")'

        if col_type_str in {"VARCHAR", "TEXT"}:
            return f'ST_GeomFromText("{geom_col}")'

        return f'"{geom_col}"'

    def detect_geometry_column(self, metadata: dict | None) -> str:
        """Authoritative geometry column detection for an asset's metadata.

        Logic hierarchy:
        1. Respect explicit metadata geometry column if present (geom_col / primary_column).
        2. Heuristic detection via 'schema' (supports both dict and list formats).
        3. Global fallback to "geometry".
        """
        if not metadata:
            return "geometry"

        # 1. Explicit metadata hint
        explicit = metadata.get("geom_col") or metadata.get("primary_column")
        if explicit:
            schema = metadata.get("schema")
            if not schema:
                return explicit
            from app.utils.schema import normalize_schema_to_list

            if explicit in normalize_schema_to_list(schema):
                return explicit

        # 2. Heuristic schema detection
        schema = metadata.get("schema")
        if schema:
            detected = self._detect_geom_col(schema)
            if detected:
                return detected

        # 3. Final default
        return "geometry"

    def detect_geometry_columns(self, metadata: dict | None) -> list[str]:
        """Return all geometry-like columns detected in metadata schema.

        Includes explicit metadata hints (geom_col/primary_column) when present.
        """
        if not metadata:
            return []

        schema = metadata.get("schema")
        cols: list[str] = self._detect_geom_cols(schema) if schema else []

        explicit = metadata.get("geom_col") or metadata.get("primary_column")
        if explicit and explicit not in cols:
            cols.append(explicit)

        return cols

    async def get_metadata(
        self,
        sql_query: str,
        *,
        source_crs: Optional[str] = None,
        skip_bounds: bool = False,
        schema_only: bool = False,
    ) -> dict:
        """Extract metadata from any SQL source.

        schema_only=True  — fast: schema + geom_col detection only, no scans
        skip_bounds=True  — standard: feature_count only, no spatial bounds scan
        default           — full: feature_count + bounds + geometry_types
        """
        try:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                self._executor,
                lambda: self._get_metadata_sync(sql_query, source_crs, skip_bounds, schema_only),
            )
        except Exception as e:
            logger.error(f"DuckDB: Metadata discovery failed: {e}")
            raise

    # -------------------------------------------------------------------------
    # Asset SQL resolution
    # -------------------------------------------------------------------------

    async def _build_physical_sql(self, asset, bucket: str) -> str:
        """Build raw SQL for a physical asset."""
        partitioned_files = self._canonical_partitioned_data_files(asset)
        if partitioned_files:
            read_uris = []
            for data_file in partitioned_files:
                local_path = await self._resolve_local_asset_file(data_file)
                read_uri = str(local_path) if local_path else f"gs://{bucket}/{data_file.storage_path}"
                read_uris.append(read_uri)
            read_sql = self._read_parquet_sql(read_uris)
            base_sql = f"SELECT * FROM {read_sql}"
            merged_sql = self._apply_delta_overlay_sql(asset, base_sql, bucket)
            available_columns = await self._get_sql_column_names(merged_sql) if self._delta_overlay_changes_columns(asset) else None
            projection = self._asset_user_projection_sql(asset, available_columns)
            return f"SELECT {projection} FROM ({merged_sql})"

        primary_file = asset.primary
        if not primary_file:
            raise ValueError(f"Physical asset {asset.id} has no primary data file")

        local_path = await self._resolve_local_asset_file(primary_file)
        read_uri = str(local_path) if local_path else f"gs://{bucket}/{primary_file.storage_path}"
        safe_uri = self._sql_literal(read_uri)
        file_format = primary_file.file_format

        if file_format in ("geoparquet", "parquet"):
            base_sql = f"SELECT * FROM parquet_scan('{safe_uri}')"
            merged_sql = self._apply_delta_overlay_sql(asset, base_sql, bucket)
            if self._delta_overlay_changes_columns(asset):
                available_columns = await self._get_sql_column_names(merged_sql)
            else:
                available_columns = await self._get_parquet_column_names(read_uri)
            projection = self._asset_user_projection_sql(asset, available_columns)
            return f"SELECT {projection} FROM ({merged_sql})"
        elif file_format in ["csv", "tsv"]:
            return f"SELECT * FROM read_csv_auto('{safe_uri}')"
        else:
            return f"SELECT * FROM st_read('{safe_uri}')"

    @staticmethod
    def _canonical_partitioned_data_files(asset) -> list:
        files = getattr(asset, "geoparquet_data_parts", None)
        if files is not None:
            return list(files)
        live_files = getattr(asset, "live_files", None) or getattr(asset, "files", []) or []
        return [
            file
            for file in live_files
            if getattr(file, "purpose", None) == "data"
            and getattr(file, "file_format", None) == "geoparquet"
            and ((getattr(file, "metadata_", None) or {}).get("tile_storage_layout") == "canonical_partitioned_geoparquet")
        ]

    @staticmethod
    def _read_parquet_sql(uris: list[str]) -> str:
        if not uris:
            raise ValueError("No parquet files were provided")
        if len(uris) == 1:
            safe_uri = DuckDBService._sql_literal(uris[0])
            return f"parquet_scan('{safe_uri}')"
        values = ", ".join(f"'{DuckDBService._sql_literal(uri)}'" for uri in uris)
        return f"read_parquet([{values}], union_by_name = true)"

    async def _get_parquet_column_names(self, read_uri: str) -> set[str] | None:
        safe_uri = self._sql_literal(read_uri)

        def _work() -> set[str]:
            rows = self.get_connection().execute(
                f"DESCRIBE SELECT * FROM parquet_scan('{safe_uri}')"
            ).fetchall()
            return {str(row[0]) for row in rows if row and row[0]}

        try:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(self._executor, _work)
        except Exception as exc:
            logger.warning(
                "duckdb_parquet_projection_schema_discovery_failed",
                read_uri=read_uri,
                error=str(exc),
            )
            return None

    async def _get_sql_column_names(self, sql: str) -> set[str] | None:
        def _work() -> set[str]:
            rows = self.get_connection().execute(
                f"DESCRIBE SELECT * FROM ({sql})"
            ).fetchall()
            return {str(row[0]) for row in rows if row and row[0]}

        try:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(self._executor, _work)
        except Exception as exc:
            logger.warning(
                "duckdb_sql_projection_schema_discovery_failed",
                error=str(exc),
            )
            return None

    def _asset_user_projection_sql(self, asset, available_columns: set[str] | None = None) -> str:
        metadata = getattr(asset, "metadata_", None) or {}
        runtime = metadata.get("tile_runtime") if isinstance(metadata.get("tile_runtime"), dict) else {}
        delta_layer = metadata.get("delta_layer") or runtime.get("delta_layer")
        if isinstance(delta_layer, dict) and delta_layer.get("enabled"):
            try:
                from app.services.gis.vector.delta_layer import build_schema_projection_sql

                return build_schema_projection_sql(
                    schema=metadata.get("schema") or runtime.get("runtime_schema") or [],
                    delta_layer=delta_layer,
                    available_columns=available_columns,
                )
            except Exception as exc:
                logger.warning("duckdb_delta_projection_failed", error=str(exc))
        schema = metadata.get("schema") or []
        if not schema:
            return "*"

        if isinstance(schema, dict):
            column_names = list(schema.keys())
        else:
            column_names = [
                str(item.get("name"))
                for item in schema
                if isinstance(item, dict) and item.get("name")
            ]
        if not column_names:
            return "*"

        if available_columns:
            skipped = [name for name in column_names if name not in available_columns]
            column_names = [name for name in column_names if name in available_columns]
            if skipped:
                logger.warning(
                    "duckdb_asset_projection_skipped_missing_columns",
                    asset_id=str(getattr(asset, "id", "")),
                    skipped_columns=skipped,
                )
            if not column_names:
                return "*"

        projected = [f'"{name.replace(chr(34), chr(34) + chr(34))}"' for name in column_names]
        return ", ".join(projected)

    def _apply_delta_overlay_sql(self, asset, base_sql: str, bucket: str) -> str:
        metadata = getattr(asset, "metadata_", None) or {}
        runtime = metadata.get("tile_runtime") if isinstance(metadata.get("tile_runtime"), dict) else {}
        delta_layer = metadata.get("delta_layer") or runtime.get("delta_layer")
        if not isinstance(delta_layer, dict) or not delta_layer.get("enabled"):
            return base_sql
        try:
            from app.services.gis.vector.delta_layer import build_delta_overlay_sql

            return build_delta_overlay_sql(
                base_sql=base_sql,
                delta_layer=delta_layer,
                bucket=bucket,
                sql_literal=self._sql_literal,
                geometry_column=self.detect_geometry_column(metadata),
                geometry_crs=metadata.get("crs"),
            )
        except Exception as exc:
            logger.error(
                "duckdb_delta_overlay_failed",
                asset_id=str(getattr(asset, "id", "")),
                error=str(exc),
                exc_info=True,
            )
            raise

    @staticmethod
    def _delta_overlay_changes_columns(asset) -> bool:
        metadata = getattr(asset, "metadata_", None) or {}
        runtime = metadata.get("tile_runtime") if isinstance(metadata.get("tile_runtime"), dict) else {}
        delta_layer = metadata.get("delta_layer") or runtime.get("delta_layer")
        if not isinstance(delta_layer, dict) or not delta_layer.get("enabled"):
            return False
        overlay = delta_layer.get("schema_overlay") if isinstance(delta_layer.get("schema_overlay"), dict) else {}
        return bool(overlay.get("renames") or overlay.get("hidden_columns") or overlay.get("added_columns"))

    async def resolve_asset_sql(self, asset_id: str, session_id: str) -> tuple:
        """Resolve an asset ID to its pre-compiled SQL and asset objects."""
        from app.models.files import Asset
        from app.services.database import database_service
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload

        session_uuid = UUID(session_id)
        asset_uuid = UUID(asset_id)

        async with database_service.get_session_maker() as db:
            stmt = (
                select(Asset)
                .where(Asset.id == asset_uuid, Asset.session_id == session_uuid, Asset.deleted_at.is_(None))
                .options(selectinload(Asset.files))
            )
            asset = (await db.execute(stmt)).scalars().first()
            if not asset:
                raise ValueError(f"Asset {asset_id} not found")

            raw_sql = await self._build_physical_sql(asset, settings.storage.gcs_bucket)
            physical_asset = asset

            # Geometry auto-cast for non-geoparquet physical assets
            schema_meta = physical_asset.metadata_ or {}
            stored_schema = schema_meta.get("schema") or {}
            stored_geom_col = self._detect_geom_col(stored_schema)

            primary_file = physical_asset.primary if physical_asset else None
            is_geoparquet = bool(
                (primary_file and primary_file.file_format == "geoparquet")
                or (physical_asset and physical_asset.geoparquet)
                or ("parquet_scan(" in raw_sql.lower())
            )

            col_type = None
            if stored_geom_col:
                if isinstance(stored_schema, dict):
                    col_type = stored_schema.get(stored_geom_col)
                elif isinstance(stored_schema, list):
                    col_type = next((item["type"] for item in stored_schema if item["name"] == stored_geom_col), None)

            needs_cast = stored_geom_col and col_type not in (None, "GEOMETRY") and not is_geoparquet
            if needs_cast:
                # Use authoritative builder for consistent behavior across API
                cast_expr = self.get_geometry_expression(schema_meta)
                final_sql = (
                    f'(SELECT * EXCLUDE ("{stored_geom_col}"), {cast_expr} AS "{stored_geom_col}" FROM ({raw_sql}))'
                )
            else:
                final_sql = f"({raw_sql})"

            return (final_sql, str(physical_asset.id), physical_asset, asset)

    # -------------------------------------------------------------------------
    # Query building
    # -------------------------------------------------------------------------

    def format_query(
        self,
        source: str,
        select: str = "*",
        where: Optional[str] = None,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
    ) -> str:
        is_cte = "WITH " in source.upper()
        from_source = f"({source}) t" if is_cte else source
        query = f"SELECT {select} FROM {from_source}"
        if where:
            query += f" WHERE {where}"
        if limit is not None:
            query += f" LIMIT {limit}"
        if offset is not None:
            query += f" OFFSET {offset}"
        return query


duckdb_service = DuckDBService()
