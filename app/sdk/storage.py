"""SDK Storage interface.

Provides the Storage class that tools use to read, write, and register
geospatial files. Works transparently across local and GCS backends.
"""

import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union
from uuid import UUID

from app.sdk._state import _context_var

logger = logging.getLogger(__name__)


class Storage:
    """Abstract storage interface that works across backends.

    Tracks published artifacts for the API to register.
    """

    def __init__(self):
        """Initialize the storage runtime state for the active task."""
        self.suppress_upload: bool = False
        # 🔹 Data Metering (Observability)
        self._input_files: List[Dict[str, Any]] = []
        self._output_files: List[Dict[str, Any]] = []
        self._total_bytes_processed: int = 0
        self._metered_files: set[tuple[Path, str]] = set()  # Prevent double-counting bytes per direction

        # 🔹 Visual context: keyed by asset_id, populated by get_path().
        # publish() inherits colormap/nodata from here
        # when the output COG has no explicit asset_metadata.
        self._visual_context: Dict[str, Any] = {}  # asset_id → visuals dict
        self._asset_runtime_cache: Dict[tuple[str, str], Dict[str, Any]] = {}


    def _meter_file(
        self,
        path: Path,
        direction: str = "input",
        asset_id: Optional[str] = None,
        display_name: Optional[str] = None,
        **extra,
    ) -> None:
        """Centralized hook for all data footprint metering.

        Ensures each unique file is counted exactly once toward the total task volume.
        """
        key = (path, direction)
        if not path.exists() or key in self._metered_files:
            return

        size = path.stat().st_size
        record = {"id": asset_id, "name": path.name, "display_name": display_name, "size_bytes": size, **extra}

        if direction == "input":
            self._input_files.append(record)
        else:
            self._output_files.append(record)

        self._total_bytes_processed += size
        self._metered_files.add(key)

    def _sanitize_local_file(self, full_path: Path, *, preserve_extension: bool = False) -> Path:
        """Rename a local file to replace special characters with underscores and normalize extensions.

        Ensures compatibility with external gateways (e.g. PMTiles server).
        """
        if not full_path.exists():
            return full_path

        from app.utils.file_handling import normalize_filename, sanitize_filename

        clean_name = sanitize_filename(full_path.name)
        if not preserve_extension:
            clean_name = normalize_filename(clean_name)

        if clean_name == full_path.name:
            return full_path

        new_path = full_path.with_name(clean_name)

        # Handle collision
        if new_path.exists() and new_path.resolve() != full_path.resolve():
            import uuid

            new_path = new_path.with_name(f"{new_path.stem}_{uuid.uuid4().hex[:4]}{new_path.suffix}")

        try:
            full_path.rename(new_path)
            logger.info(f"Sanitized file name: '{full_path.name}' -> '{new_path.name}'")
            return new_path
        except Exception as e:
            logger.warning(f"Failed to rename file for sanitization: {e}")
            return full_path

    def _resolve_path(self, path: Union[str, Path]) -> Path:
        """Resolve a path relative to the workspace and verify boundaries."""
        state = _context_var.get()
        workspace_str = state.workspace_path if state else None

        if not workspace_str:
            workspace = Path.cwd().resolve()
        else:
            workspace = Path(workspace_str).resolve()

        if not isinstance(path, (str, Path, os.PathLike)):
            raise TypeError(
                f"Expected a file path (str or Path), got {type(path).__name__}."
            )
        p = Path(path)
        if not p.is_absolute():
            # If path already looks like it starts with the workspace, don't re-join it
            path_str = str(path).lstrip("/\\")
            if workspace_str and path_str.startswith(workspace_str):
                p = Path(path).resolve()
            else:
                p = workspace / path_str

        try:
            resolved_path = p.resolve()
        except Exception:
            resolved_path = p

        if not str(resolved_path).startswith(str(workspace)):
            raise ValueError(f"Access denied: path '{path}' is outside the allowed workspace boundary '{workspace}'.")

        return resolved_path

    def _get_runtime_context(self) -> tuple[Optional[str], Path]:
        """Return the current execution session and workspace."""
        state = _context_var.get()
        session_id = state.session_id if state else None
        workspace = Path(state.workspace_path) if state and state.workspace_path else Path.cwd()
        return session_id, workspace

    @staticmethod
    def _is_asset_id_handle(handle: str) -> bool:
        try:
            UUID(str(handle))
            return True
        except Exception:
            return False

    def _cache_asset_runtime_record(
        self,
        session_id: str,
        handle: str,
        record: Optional[dict[str, Any]],
    ) -> Optional[dict[str, Any]]:
        """Cache runtime records under all stable lookup keys for this task."""
        if not record:
            return None

        cache_keys = {str(handle), str(record.get("asset_id") or "")}
        display_name = str(record.get("display_name") or "").strip()
        if display_name:
            cache_keys.add(display_name)
            cache_keys.add(display_name.lower())

        for key in cache_keys:
            if key:
                self._asset_runtime_cache[(session_id, key)] = record
        return record

    def _get_asset_runtime_record(self, session_id: Optional[str], handle: str) -> Optional[dict[str, Any]]:
        """Resolve an asset handle through the centralized worker-safe DB proxy."""
        if not session_id or not handle:
            return None

        cache_key = (session_id, str(handle))
        cached = self._asset_runtime_cache.get(cache_key)
        if cached is not None:
            return cached

        from app.sdk import db as sdk_db

        record = sdk_db.get_session_asset_runtime_record(session_id, str(handle))
        if not isinstance(record, dict) or not record.get("asset_id"):
            return None
        return self._cache_asset_runtime_record(session_id, handle, record)

    def _guard_existing_vector_replacement(
        self,
        *,
        asset_id: str,
        file_format: str,
        purpose: str,
        file_metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        from app.core.config import settings

        if not settings.vector_tiles.delta_layer_enabled:
            return
        if purpose != "data" or file_format not in {"geoparquet", "parquet"}:
            return
        meta = file_metadata or {}
        if meta.get("tile_storage_layout") in {
            "canonical_partitioned_geoparquet",
            "single_runtime_ready_parquet",
        }:
            return
        raise RuntimeError("storage.edit_layer must be used for existing vector data edits")

    @property
    def edit_layer(self):
        return _EditLayerStorageFacade(self)

    def _discover_source_crs_from_inputs(self) -> Optional[str]:
        """Infer a source CRS from already-resolved input asset IDs via live DB lookup."""
        from app.sdk import db as sdk_db

        seen_ids = set()
        for record in self._input_files:
            asset_id = record.get("id")
            if not asset_id or asset_id in seen_ids or not self._is_asset_id_handle(str(asset_id)):
                continue
            seen_ids.add(asset_id)

            try:
                asset = sdk_db.get_asset(asset_id)
            except Exception:
                continue

            meta = dict((asset or {}).get("metadata_") or {})
            crs = meta.get("crs") or ((meta.get("raster_facts") or {}).get("crs"))
            if crs:
                return crs

        return None

    def _ensure_uploaded(self, file_path: Path) -> Optional[str]:
        """Upload a single file to GCS with error handling.

        Returns:
            GCS key if uploaded successfully, None otherwise.
        """
        if self.suppress_upload:
            logger.debug(f"suppress_upload=True, skipping GCS upload: {file_path.name}")
            return None

        from app.utils.general import run_async

        state = _context_var.get()
        session_id = state.session_id if state else None
        if not session_id:
            logger.debug("No session_id available, skipping GCS upload")
            return None

        try:
            file_size = file_path.stat().st_size
            logger.debug(f"Uploading to GCS: {file_path.name} ({file_size} bytes)")

            from app.services.storage.factory import get_storage_provider
            from app.core.config import settings

            storage_provider = get_storage_provider()
            bucket = settings.storage.gcs_bucket

            gcs_key = f"sessions/{session_id}/assets/{file_path.name}"

            run_async(storage_provider.upload_file_from_path(str(file_path), bucket, gcs_key))

            logger.debug(f"Upload successful: {file_path.name} -> {gcs_key}")
            return gcs_key

        except Exception as e:
            logger.error(f"Upload failed for {file_path.name}: {e}")
            raise RuntimeError(f"Failed to upload {file_path.name}: {e}") from e

    def purge_local(self) -> None:
        """Wipe the entire task workspace directory."""
        import shutil
        state = _context_var.get()
        workspace = Path(state.workspace_path) if state and state.workspace_path else None
        if workspace and workspace.exists():
            shutil.rmtree(workspace, ignore_errors=True)
            logger.debug(f"purge_local: Removed workspace {workspace}")

    def _resolve_publish_path(self, path: Union[str, Path]) -> Path:
        full_path = self._resolve_path(path)
        if not full_path.exists():
            logger.error(f"publish failed: file not found at {full_path}")
            raise FileNotFoundError(f"Tool claimed to produce '{path}', but the file does not exist locally.")
        return full_path

    def publish(
        self,
        path: Union[str, Path],
        asset_id: Optional[str] = None,
        name: Optional[str] = None,
        file_format: Optional[str] = None,
        purpose: str = "data",
        asset_metadata: Optional[Dict[str, Any]] = None,
        file_metadata: Optional[Dict[str, Any]] = None,
        root_asset_id: Optional[str] = None,
        parent_asset_id: Optional[str] = None,
        container_asset_id: Optional[str] = None,
        asset_role: Optional[str] = None,
        kind: Optional[str] = None,
    ) -> Dict[str, Any]:
        """The single, unified entry point for putting a file into the data catalog.

        Pure I/O: resolves, validates, uploads, and records the file as an artifact.

        Returns:
            Dict describing the published artifact (gcs_path, size, metadata, etc.)

        Note: PMTiles (viz) generation is NOT performed here. It is handled as a
        post-execution step in the worker to keep storage as pure I/O.
        """
        import uuid as _uuid
        from app.utils.file_handling import determine_file_format, get_potential_sidecars, get_file_format

        # 1. Resolve and Validate Path
        full_path = self._resolve_publish_path(path)

        # 2. Check for Suppression (Workflows)
        if self.suppress_upload:
            logger.debug(f"suppress_upload=True, validated existence but ignoring registration for: {path}")
            return {"asset_id": asset_id or str(_uuid.uuid4()), "path": str(path), "uploaded": False}

        # 3. Resolve Identity
        final_asset_id = asset_id or str(_uuid.uuid4())

        # 4. Local Processing
        full_path = self._sanitize_local_file(full_path)
        if not file_format:
            file_format = determine_file_format(full_path)

        # 6. Register the main file slot
        # Auto-derive asset metadata for GeoParquet outputs when not provided.
        if file_format == "geoparquet" and not asset_metadata:
            try:
                from app.services.gis.vector.metadata import canonical_geoparquet_metadata

                derived_name = name or full_path.stem
                derived = canonical_geoparquet_metadata(full_path, layer_name=derived_name)
                asset_metadata = derived
            except Exception as _e:
                logger.warning(f"[storage.publish] GeoParquet metadata derivation failed for {full_path.name}: {_e}")

        # Auto-derive asset metadata for COG outputs when not provided.
        elif file_format == "cog" and not asset_metadata:
            try:
                from app.services.gis.raster.metadata import extract_raster_metadata, split_raster_metadata

                full_meta = extract_raster_metadata(full_path, compute_stats=True, approx_stats=True)
                derived_asset_meta, derived_file_meta = split_raster_metadata(full_meta)
                asset_metadata = derived_asset_meta
                if not file_metadata:
                    file_metadata = derived_file_meta
            except Exception as _e:
                logger.warning(f"[storage.publish] COG metadata derivation failed for {full_path.name}: {_e}")

        # Auto-derive asset metadata for plain parquet and CSV outputs when not provided.
        elif file_format in ("parquet", "csv") and not asset_metadata:
            try:
                from app.services.gis.tabular.metadata import extract_tabular_metadata

                asset_metadata = extract_tabular_metadata(full_path)
            except Exception as _e:
                logger.warning(f"[storage.publish] Tabular metadata derivation failed for {full_path.name}: {_e}")

        # Inherit colormap/nodata from any source asset read during this execution.
        if file_format == "cog" and self._visual_context:
            merged_visuals: Dict[str, Any] = {}
            for v in self._visual_context.values():
                merged_visuals.update(v)
            if merged_visuals:
                asset_metadata = asset_metadata or {}
                visuals = asset_metadata.get("visuals") or {}
                for k, v in merged_visuals.items():
                    if v is not None and k not in visuals:
                        visuals[k] = v
                if visuals:
                    asset_metadata["visuals"] = visuals

        # Apply name/metadata to the Asset level (after auto-derivation)
        artifact = self._publish_local_artifact(
            full_path,
            asset_id=final_asset_id,
            name=name,
            file_format=file_format,
            purpose=purpose,
            file_metadata=file_metadata,
            asset_metadata=asset_metadata,
            root_asset_id=root_asset_id,
            parent_asset_id=parent_asset_id,
            container_asset_id=container_asset_id,
            asset_role=asset_role,
            kind=kind,
        )

        # 7. Register sidecars
        if full_path.is_file():
            sidecars = get_potential_sidecars(full_path)
            for sidecar_path in sidecars:
                if sidecar_path.exists():
                    try:
                        self._publish_local_artifact(
                            sidecar_path,
                            asset_id=final_asset_id,
                            name=name,
                            file_format=get_file_format(sidecar_path),
                            purpose="sidecar",
                            file_metadata=None,
                            asset_metadata=None,
                            root_asset_id=root_asset_id,
                            parent_asset_id=parent_asset_id,
                            container_asset_id=container_asset_id,
                            asset_role=asset_role,
                            kind=kind,
                        )
                    except Exception as e:
                        logger.warning(f"[storage.publish] Skipping sidecar {sidecar_path.name}: {e}")

        return artifact

    def _normalize_output_name(
        self, full_path: Path, asset_id: str, file_format: Optional[str], purpose: str
    ) -> tuple[Path, str]:
        """Rename local output to deterministic ID-as-Path, return (path, human_name)."""
        from app.utils.file_handling import get_preserved_suffix, get_storage_extension_for_format

        human_filename = full_path.name
        ext = get_storage_extension_for_format(file_format) if file_format else full_path.suffix.lstrip(".")

        version_suffix = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target_name = f"{asset_id}__{version_suffix}.{ext}" if ext else f"{asset_id}__{version_suffix}"
        if purpose == "viz":
            target_name = f"{asset_id}__{version_suffix}.pmtiles"
        if purpose == "sidecar":
            target_name = f"{asset_id}__{version_suffix}{get_preserved_suffix(full_path.name)}"

        if full_path.name != target_name:
            new_path = full_path.parent / target_name
            if new_path.exists() and new_path.resolve() != full_path.resolve():
                new_path.unlink()
            full_path.rename(new_path)
            full_path = new_path

        return full_path, human_filename

    def _publish_local_artifact(
        self,
        full_path: Path,
        *,
        asset_id: str,
        name: Optional[str],
        file_format: Optional[str],
        purpose: str,
        file_metadata: Optional[Dict[str, Any]],
        asset_metadata: Optional[Dict[str, Any]],
        root_asset_id: Optional[str],
        parent_asset_id: Optional[str],
        container_asset_id: Optional[str],
        asset_role: Optional[str],
        kind: Optional[str],
    ) -> Dict[str, Any]:
        full_path, human_filename = self._normalize_output_name(full_path, asset_id, file_format, purpose)
        gcs_path = self._ensure_uploaded(full_path)

        state = _context_var.get()
        workspace_path = state.workspace_path if state else None
        artifact = self._build_artifact(
            full_path,
            workspace_path,
            asset_id=asset_id,
            file_format=file_format,
            purpose=purpose,
            file_metadata=file_metadata,
            asset_metadata=asset_metadata,
            asset_name=name,
            root_asset_id=root_asset_id,
            parent_asset_id=parent_asset_id,
            container_asset_id=container_asset_id,
            asset_role=asset_role,
            kind=kind,
            human_filename=human_filename,
            gcs_path=gcs_path,
        )



        self._meter_file(
            full_path,
            direction="output",
            asset_id=asset_id,
            display_name=name or human_filename,
            file_format=file_format,
            purpose=purpose,
        )

        return artifact

    def _build_artifact(
        self,
        full_path: Path,
        workspace_path: Optional[str],
        *,
        asset_id: Optional[str],
        file_format: Optional[str],
        purpose: str,
        file_metadata: Optional[Dict[str, Any]],
        asset_metadata: Optional[Dict[str, Any]],
        asset_name: Optional[str],
        root_asset_id: Optional[str],
        parent_asset_id: Optional[str],
        container_asset_id: Optional[str],
        asset_role: Optional[str],
        kind: Optional[str],
        human_filename: str,
        gcs_path: Optional[str],
    ) -> Dict[str, Any]:
        try:
            workspace = Path(workspace_path).resolve() if workspace_path else Path.cwd().resolve()
            rel_path = str(full_path.resolve().relative_to(workspace))
        except Exception:
            rel_path = full_path.name

        artifact = {
            "asset_id": asset_id,
            "name": asset_name,
            "file_format": file_format,
            "purpose": purpose,
            "path": rel_path,
            "local_path": str(full_path),
            "filename": human_filename,
            "size": full_path.stat().st_size if full_path.exists() else 0,
            "uploaded": True,
            "gcs_path": gcs_path,
            "metadata": file_metadata or {},
            "asset_metadata": asset_metadata or {},
            "root_asset_id": root_asset_id,
            "parent_asset_id": parent_asset_id,
            "container_asset_id": container_asset_id,
            "asset_role": asset_role,
            "kind": kind,
        }
        return artifact

    def get_io_metrics(self) -> Dict[str, Any]:
        """Return captured data metering stats for the reporting engine."""
        return {
            "inputs": self._input_files,
            "outputs": self._output_files,
            "total_bytes": self._total_bytes_processed,
            "file_count": len(self._input_files) + len(self._output_files),
        }

    def reset_tracking(self) -> None:
        """Reset internal state between tool executions."""
        self._input_files.clear()
        self._output_files.clear()
        self._total_bytes_processed = 0
        self._metered_files.clear()
        self._visual_context.clear()


    # ------------------------------------------------------------------ #
    #  Private download helpers                                           #
    # ------------------------------------------------------------------ #
    def _download_from_gcs_uri(self, handle: str) -> Path:
        """Download a raw gs://bucket/key URI directly into the workspace."""
        from app.services.storage.factory import get_storage_provider

        uri_parts = handle[5:].split("/", 1)
        if len(uri_parts) < 2:
            raise ValueError(f"Invalid GCS URI: {handle}")

        bucket, key = uri_parts
        full_path = self._resolve_path(Path(key).name)

        if full_path.exists():
            return full_path

        logger.info(f"Downloading external GCS asset: {handle} -> {full_path}")
        self._download_to_path(get_storage_provider(), bucket, key, full_path)
        return full_path

    def _download_to_path(
        self, storage_provider, bucket: str, key: str, dest_path: Path, *, track: bool = True
    ) -> None:
        """Shared download helper."""
        from app.utils.general import run_async

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        run_async(storage_provider.download_file_to_path(bucket, key, str(dest_path)))

    def _download_directory_asset(
        self,
        full_path: Path,
        session_id: str,
        workspace: Path,
        storage_provider,
        *,
        gcs_key_prefix: Optional[str] = None,
    ) -> None:
        """Download all objects under a directory prefix from GCS.

        Uses ``gcs_key_prefix`` (the authoritative GCS prefix from the DB) when
        provided, falling back to the canonical new-format prefix only if unknown.
        """
        from app.core.config import settings
        from app.utils.general import run_async

        bucket = settings.storage.gcs_bucket
        # Use the authoritative key prefix from the DB when available so that
        # files stored under the old flat layout are still found.
        if gcs_key_prefix:
            prefix = gcs_key_prefix.rstrip("/") + "/"
        else:
            prefix = f"sessions/{session_id}/assets/{full_path.relative_to(workspace)}/"

        keys = run_async(storage_provider.list_objects(bucket, prefix))

        if keys:
            for obj_key in keys:
                # Strip the directory prefix to get the relative sub-path.
                rel = obj_key[len(prefix):] if obj_key.startswith(prefix) else Path(obj_key).name
                local_dest = full_path / rel
                self._download_to_path(storage_provider, bucket, obj_key, local_dest)

    def _download_file_with_sidecars(
        self,
        full_path: Path,
        session_id: str,
        workspace: Path,
        storage_provider,
        *,
        gcs_key: Optional[str] = None,
    ) -> None:
        """Download a single file and any sidecar files from GCS.

        Uses ``gcs_key`` (the authoritative GCS object key from the DB) when
        provided, falling back to the canonical new-format key only if unknown.
        This ensures files uploaded under the old flat ``{session_id}/`` prefix
        are still found after the path restructure to ``sessions/{session_id}/assets/``.
        """
        import os
        import uuid
        from app.core.config import settings
        from app.utils.file_handling import get_potential_sidecars

        bucket = settings.storage.gcs_bucket
        # Use the exact key from the DB; never reconstruct it from a local path.
        key = gcs_key or f"sessions/{session_id}/assets/{full_path.relative_to(workspace)}"
        tmp_path = f"{full_path}.{uuid.uuid4()}.tmp"
        self._download_to_path(storage_provider, bucket, key, Path(tmp_path), track=False)
        os.rename(tmp_path, full_path)

        for sidecar_path in get_potential_sidecars(full_path):
            if not sidecar_path.exists():
                try:
                    # Sidecars don't have their own DB entry, so we always derive
                    # their key relative to the main file's directory.
                    sidecar_key = f"sessions/{session_id}/assets/{sidecar_path.relative_to(workspace)}"
                    self._download_to_path(storage_provider, bucket, sidecar_key, sidecar_path)
                except (FileNotFoundError, Exception):
                    pass

    # ------------------------------------------------------------------ #
    #  Public API                                                          #
    # ------------------------------------------------------------------ #

    def get_path(self, path: Union[str, Path]) -> Path:
        """Return a local Path to the asset, downloading from GCS if needed.

        Accepts asset alias, asset name, or a raw GCS URI (gs://).
        Use this in tool code to get a local file path for any asset.

        Supports direct filenames, asset aliases, asset names, and raw GCS URIs (gs://).
        """
        handle = str(path)

        if handle.startswith("gs://"):
            return self._download_from_gcs_uri(handle)

        session_id, workspace = self._get_runtime_context()
        filename = handle
        metadata = None
        gcs_key: Optional[str] = None
        runtime_record: Optional[dict[str, Any]] = None
        resolved_asset_id: Optional[str] = None
        ctx = _context_var.get()

        if session_id:
            in_memory_aliases: dict = (ctx.asset_aliases if ctx is not None else {}) or {}
            resolved_handle = handle
            if in_memory_aliases:
                from app.services.assets.aliases import normalize_asset_alias
                normalized = normalize_asset_alias(handle)
                if normalized and normalized in in_memory_aliases:
                    resolved_handle = in_memory_aliases[normalized]

            runtime_record = self._get_asset_runtime_record(session_id, resolved_handle)
            if runtime_record:
                resolved_asset_id = str(runtime_record.get("asset_id") or "") or None
                filename = runtime_record.get("filename") or filename
                metadata = runtime_record.get("metadata") or metadata
                gcs_key = runtime_record.get("gcs_key") or gcs_key

        full_path = self._resolve_path(filename)
        logger.debug(f"get_path called: {path} -> {full_path}")

        if not full_path.exists():
            logger.debug(f"File {filename} not found locally, checking GCS...")

            _asset_label = (runtime_record.get("display_name") if runtime_record else None) or filename
            try:
                from app.sdk import runtime as _runtime
                if _runtime.context.is_initialized():
                    _runtime.context.report_progress(f"Downloading {_asset_label}…")
            except Exception:
                pass

            try:
                from app.utils.file_handling import is_directory_asset
                from app.services.storage.factory import get_storage_provider

                if session_id and workspace:
                    storage_provider = get_storage_provider()

                    if is_directory_asset(full_path):
                        # For directory assets the gcs_key is the key of the
                        # directory "marker" object; strip the filename to get
                        # just the prefix.
                        gcs_key_prefix = (
                            str(Path(gcs_key).parent) if gcs_key else None
                        )
                        self._download_directory_asset(
                            full_path, session_id, workspace, storage_provider,
                            gcs_key_prefix=gcs_key_prefix,
                        )
                    else:
                        self._download_file_with_sidecars(
                            full_path, session_id, workspace, storage_provider,
                            gcs_key=gcs_key,
                        )


            except Exception as e:
                logger.error(f"Error downloading from GCS: {e}")
                raise FileNotFoundError(f"File not found: {filename}") from e

        # 🔹 Carry source visuals so publish() can auto-inherit colormap/nodata
        visuals = (metadata or {}).get("visuals") or {}
        if visuals and resolved_asset_id:
            self._visual_context[resolved_asset_id] = visuals

        # 🔹 Data Metering (Input Hook)
        display_name = None
        if runtime_record:
            display_name = runtime_record.get("display_name")
        self._meter_file(
            full_path,
            direction="input",
            asset_id=resolved_asset_id,
            display_name=display_name,
        )
        return full_path

    def replace(
        self,
        path: Union[str, Path],
        asset_id: str,
        name: Optional[str] = None,
        asset_metadata: Optional[Dict[str, Any]] = None,
        file_metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Overwrite an existing asset's data in-place.

        Replaces the parquet file and triggers PMTiles regeneration, keeping the
        same asset_id. The old GCS file is deleted after DB commit.

        Use for: add_column, compute_field, rename_column, type_cast (same features, changed attributes).
        Use publish() for: filter, clip, spatial_join (creates a new derived layer).
        """
        return self.publish(
            path,
            asset_id=asset_id,
            name=name,
            purpose="data",
            file_format="geoparquet",
            asset_metadata=asset_metadata,
            file_metadata=file_metadata,
        )


def _run_async_from_sync(coro):
    import asyncio

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    if loop.is_running():
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(lambda: asyncio.run(coro)).result()
    return loop.run_until_complete(coro)


class _EditLayerStorageFacade:
    def __init__(self, storage: Storage):
        self._storage = storage

    def _resolve(self, handle: str) -> tuple[str, str, str | None]:
        session_id, _ = self._storage._get_runtime_context()
        state = _context_var.get()
        aliases = getattr(state, "asset_aliases", None) or {}
        if str(handle) in aliases:
            asset_id = str(aliases[str(handle)])
        else:
            record = self._storage._get_asset_runtime_record(session_id, handle)
            asset_id = str(record.get("asset_id") if record else handle)
        user_id = str(state.user_id) if state and state.user_id else None
        return str(session_id), asset_id, user_id

    @staticmethod
    def _ok(result: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, **(result or {})}

    def rename_column(self, asset_id: str, old_name: str, new_name: str) -> dict[str, Any]:
        session_id, resolved_id, user_id = self._resolve(asset_id)
        from app.services.gis.vector.edit_layer import rename_vector_column_overlay

        return self._ok(_run_async_from_sync(rename_vector_column_overlay(
            asset_id=resolved_id,
            session_id=session_id,
            user_id=user_id,
            old_name=old_name,
            new_name=new_name,
            actor="sdk.storage.edit_layer.rename_column",
        )))

    def add_column(self, asset_id: str, name: str, column_type: str = "VARCHAR", default: Any = None) -> dict[str, Any]:
        session_id, resolved_id, user_id = self._resolve(asset_id)
        from app.services.gis.vector.edit_layer import add_vector_column_overlay

        return self._ok(_run_async_from_sync(add_vector_column_overlay(
            asset_id=resolved_id,
            session_id=session_id,
            user_id=user_id,
            name=name,
            column_type=column_type,
            default=default,
            actor="sdk.storage.edit_layer.add_column",
        )))

    def hide_column(self, asset_id: str, name: str) -> dict[str, Any]:
        session_id, resolved_id, user_id = self._resolve(asset_id)
        from app.services.gis.vector.edit_layer import hide_vector_column_overlay

        return self._ok(_run_async_from_sync(hide_vector_column_overlay(
            asset_id=resolved_id,
            session_id=session_id,
            user_id=user_id,
            name=name,
            actor="sdk.storage.edit_layer.hide_column",
        )))

    def update_rows(self, asset_id: str, *, fids: list[str], values: dict[str, Any]) -> dict[str, Any]:
        session_id, resolved_id, user_id = self._resolve(asset_id)
        updates = [{"fid": fid, "values": values} for fid in fids]
        from app.services.gis.vector.edit_layer import update_vector_rows_overlay

        return self._ok(_run_async_from_sync(update_vector_rows_overlay(
            asset_id=resolved_id,
            session_id=session_id,
            user_id=user_id,
            updates=updates,
            actor="sdk.storage.edit_layer.update_rows",
        )))

    def delete_rows(self, asset_id: str, fids: list[str]) -> dict[str, Any]:
        session_id, resolved_id, user_id = self._resolve(asset_id)
        from app.services.gis.vector.edit_layer import delete_vector_rows_overlay

        return self._ok(_run_async_from_sync(delete_vector_rows_overlay(
            asset_id=resolved_id,
            session_id=session_id,
            user_id=user_id,
            fids=fids,
            actor="sdk.storage.edit_layer.delete_rows",
        )))

    def insert_rows(self, asset_id: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
        session_id, resolved_id, user_id = self._resolve(asset_id)
        from app.services.gis.vector.edit_layer import insert_vector_rows_overlay

        return self._ok(_run_async_from_sync(insert_vector_rows_overlay(
            asset_id=resolved_id,
            session_id=session_id,
            user_id=user_id,
            rows=rows,
            actor="sdk.storage.edit_layer.insert_rows",
        )))

    def compact(self, asset_id: str, force: bool = False) -> dict[str, Any]:
        session_id, resolved_id, user_id = self._resolve(asset_id)
        from app.services.gis.vector.compaction import compact_vector_delta_layer

        return self._ok(_run_async_from_sync(compact_vector_delta_layer(
            asset_id=resolved_id,
            session_id=session_id,
            user_id=user_id,
            actor="sdk.storage.edit_layer.compact",
            force=force,
        )))
