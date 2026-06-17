"""Centralized GCS authentication setup (ADC-first with optional secret env)."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Dict

from app.core.config import settings
from app.core.logging import logger

_ADC_TEMP_FILE: str | None = None


def _materialize_service_account_json_env() -> str | None:
    """Write the raw service account JSON env var to a temp file for ADC consumers."""
    global _ADC_TEMP_FILE

    raw_json = settings.storage.gcs_service_account_json
    if not raw_json:
        return None

    if _ADC_TEMP_FILE and Path(_ADC_TEMP_FILE).exists():
        return _ADC_TEMP_FILE

    try:
        credential_info = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Invalid GCS_SERVICE_ACCOUNT_JSON secret payload.") from exc

    fd, temp_path = tempfile.mkstemp(prefix="gcs-sa-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(credential_info, handle)
    os.chmod(temp_path, 0o600)
    _ADC_TEMP_FILE = temp_path
    return temp_path


def configure_gcs_auth() -> Dict[str, str]:
    """Configure auth for GCS + GDAL /vsigs/ access.

    Priority:
    1. GOOGLE_APPLICATION_CREDENTIALS (pre-set env)
    2. GCS_SERVICE_ACCOUNT_JSON (Secret Manager-backed env var)
    3. GCS_KEY_PATH (path to service account JSON file)
    4. GCS_HMAC_ACCESS_KEY / GCS_HMAC_SECRET_KEY
    5. ADC fallback (ambient)
    """
    from osgeo import gdal

    # GDAL Cloud Optimization Settings
    gdal.SetConfigOption("GS_NO_SIGN_REQUEST", "NO")
    gdal.SetConfigOption("GS_PROJECT_ID", settings.storage.gcp_project_id)
    gdal.SetConfigOption("GDAL_DISABLE_READDIR_ON_OPEN", "NO")
    gdal.SetConfigOption("GDAL_G_CHECK_OAUTH2_REFRESH_TOKEN", "YES")

    # High concurrency / HTTP optimizations for /vsigs/
    gdal.SetConfigOption("GDAL_HTTP_MULTIPLEX", "YES")
    gdal.SetConfigOption("GDAL_HTTP_MERGE_CONSECUTIVE_RANGES", "YES")
    gdal.SetConfigOption("GDAL_MAX_HTTP_CONNECTIONS", "200")
    gdal.SetConfigOption("VSI_CACHE", "FALSE")
    gdal.SetConfigOption("VSI_CACHE_SIZE", None)
    # Shapefile uploads arrive as a bundle of sidecars. If the .shx index is
    # absent or not immediately visible through VSI, allow GDAL to rebuild it.
    gdal.SetConfigOption("SHAPE_RESTORE_SHX", "YES")

    # 2) Secret-backed raw service account JSON (GCS_SERVICE_ACCOUNT_JSON)
    key_path = _materialize_service_account_json_env()
    if key_path:
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = key_path
        logger.info("[GCS] Using service account credentials from GCS_SERVICE_ACCOUNT_JSON")
        return {"mode": "service_account", "details": "GCS_SERVICE_ACCOUNT_JSON"}

    # 3) GCS_KEY_PATH (file path to service account JSON)
    if settings.storage.gcs_key_path:
        key_file = Path(settings.storage.gcs_key_path)
        if key_file.exists():
            os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(key_file)
            logger.info("[GCS] Using service account credentials from GCS_KEY_PATH")
            return {"mode": "service_account", "details": "GCS_KEY_PATH"}
        else:
            logger.warning("[GCS] GCS_KEY_PATH set but file not found: %s", settings.storage.gcs_key_path)

    # 4) HMAC keys (for GCS interoperability)
    if settings.storage.gcs_hmac_access_key and settings.storage.gcs_hmac_secret_key:
        os.environ.setdefault("GS_ACCESS_KEY_ID", settings.storage.gcs_hmac_access_key)
        os.environ.setdefault("GS_SECRET_ACCESS_KEY", settings.storage.gcs_hmac_secret_key)
        return {"mode": "hmac", "details": "GCS_HMAC_*"}

    # 5) ADC (ambient — GCE metadata server in prod, no key needed)
    return {"mode": "adc", "details": "ambient"}
