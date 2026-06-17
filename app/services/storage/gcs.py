from typing import Dict, List, Optional
import asyncio
import os
import logging
import datetime
import time
from google.cloud import storage
from google.cloud.storage import transfer_manager, retry as storage_retry
from google.auth import default as google_auth_default
from google.auth import impersonated_credentials
from google.auth import credentials as google_auth_credentials
from google.auth.transport.requests import Request as GoogleAuthRequest
from app.services.storage.base import StorageProvider
from app.core.config import settings
from app.core.logging import logger
import httpx
import requests
from urllib3.exceptions import HTTPError as Urllib3HTTPError
from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception_type,
    before_sleep_log,
)
from google.api_core import exceptions as gcp_exceptions

def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "t", "yes", "y", "on"}


# Timeout configuration for GCS API calls (in seconds)
GCS_CONNECT_TIMEOUT = int(os.getenv("GCS_CONNECT_TIMEOUT_SECONDS", "30"))
GCS_READ_TIMEOUT = int(os.getenv("GCS_READ_TIMEOUT_SECONDS", "900"))
GCS_UPLOAD_TIMEOUT = int(os.getenv("GCS_UPLOAD_TIMEOUT_SECONDS", "1800"))
GCS_UPLOAD_RETRY_DEADLINE = int(
    os.getenv("GCS_UPLOAD_RETRY_DEADLINE_SECONDS", "3600")
)
GCS_DOWNLOAD_RETRY_DEADLINE = int(
    os.getenv("GCS_DOWNLOAD_RETRY_DEADLINE_SECONDS", str(GCS_READ_TIMEOUT))
)
GCS_REQUEST_TIMEOUT = (GCS_CONNECT_TIMEOUT, GCS_READ_TIMEOUT)
GCS_UPLOAD_REQUEST_TIMEOUT = (GCS_CONNECT_TIMEOUT, GCS_UPLOAD_TIMEOUT)
GCS_UPLOAD_RETRY = storage_retry.DEFAULT_RETRY.with_deadline(GCS_UPLOAD_RETRY_DEADLINE)
GCS_DOWNLOAD_RETRY = storage_retry.DEFAULT_RETRY.with_deadline(GCS_DOWNLOAD_RETRY_DEADLINE)

# Parallel I/O configuration. Parallel upload is fast on stable networks, but it
# is intentionally configurable because Docker/WSL DNS hiccups can kill worker
# subprocesses while large artifacts are being published.
GCS_PARALLEL_THRESHOLD = int(os.getenv("GCS_PARALLEL_THRESHOLD_BYTES", str(64 * 1024 * 1024)))
GCS_PARALLEL_MAX_BYTES = int(os.getenv("GCS_PARALLEL_MAX_BYTES", str(32 * 1024 * 1024)))
GCS_CHUNK_SIZE = int(os.getenv("GCS_CHUNK_SIZE_BYTES", str(64 * 1024 * 1024)))
GCS_SERIAL_CHUNK_SIZE = int(
    os.getenv("GCS_SERIAL_CHUNK_SIZE_BYTES", str(min(GCS_CHUNK_SIZE, 64 * 1024 * 1024)))
)
GCS_RESUMABLE_CHUNK_THRESHOLD = int(
    os.getenv("GCS_RESUMABLE_CHUNK_THRESHOLD_BYTES", str(8 * 1024 * 1024))
)
GCS_UPLOAD_FALLBACK_ENABLED = _env_bool("GCS_UPLOAD_FALLBACK_ENABLED", True)
GCS_UPLOAD_FALLBACK_CHUNK_SIZE = int(
    os.getenv("GCS_UPLOAD_FALLBACK_CHUNK_SIZE_BYTES", str(8 * 1024 * 1024))
)
GCS_MAX_WORKERS = int(os.getenv("GCS_MAX_WORKERS", "8"))
GCS_PARALLEL_UPLOAD_ENABLED = _env_bool("GCS_PARALLEL_UPLOAD_ENABLED", False)
GCS_PARALLEL_DOWNLOAD_ENABLED = _env_bool("GCS_PARALLEL_DOWNLOAD_ENABLED", False)
GCS_TRANSFER_WORKER_TYPE = os.getenv("GCS_TRANSFER_WORKER_TYPE", "thread").strip().lower()
if GCS_TRANSFER_WORKER_TYPE not in {"thread", "process"}:
    logger.warning("[GCS] Invalid GCS_TRANSFER_WORKER_TYPE=%s; using thread.", GCS_TRANSFER_WORKER_TYPE)
    GCS_TRANSFER_WORKER_TYPE = "thread"

# Retry configuration for GCS operations
GCS_RETRY_ATTEMPTS = int(os.getenv("GCS_RETRY_ATTEMPTS", "5"))
GCS_RETRY_WAIT_MIN = int(os.getenv("GCS_RETRY_WAIT_MIN_SECONDS", "1"))
GCS_RETRY_WAIT_MAX = int(os.getenv("GCS_RETRY_WAIT_MAX_SECONDS", "30"))

# Network and transient errors that should trigger retries
GCS_RETRYABLE_EXCEPTIONS = (
    gcp_exceptions.ServiceUnavailable,
    gcp_exceptions.InternalServerError,
    gcp_exceptions.TooManyRequests,
    gcp_exceptions.DeadlineExceeded,
    gcp_exceptions.RetryError,
    ConnectionError,
    TimeoutError,
    httpx.ConnectTimeout,
    httpx.ReadTimeout,
    httpx.NetworkError,
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
    Urllib3HTTPError,
)


class GCSResumableUploadError(RuntimeError):
    """Safe-to-surface failure raised when GCS rejects resumable upload init."""

    def __init__(self, status_code: int, code: str, user_message: str):
        super().__init__(user_message)
        self.status_code = status_code
        self.code = code
        self.user_message = user_message


class GCSStorageProvider(StorageProvider):
    def get_path_identifier(self, bucket: str, key: str) -> str:
        return f"gs://{bucket}/{key}"

    def __init__(self, project_id: str):
        from app.services.storage.gcs_auth import configure_gcs_auth
        configure_gcs_auth()

        self.project_id = project_id
        self.credentials, _ = google_auth_default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        self.signing_service_account_email = ""
        self.signing_credentials = None

        self.client = storage.Client(project=project_id, credentials=self.credentials)
        self._configure_signing_credentials()
        logger.info(
            "[GCS] Client initialised "
            "(connect_timeout=%ss, read_timeout=%ss, upload_timeout=%ss, "
            "upload_retry_deadline=%ss, download_retry_deadline=%ss, retry_attempts=%s, "
            "chunk_size=%s, serial_chunk_size=%s, parallel_upload=%s, parallel_download=%s, "
            "parallel_threshold=%s, parallel_max_bytes=%s, upload_fallback=%s, upload_fallback_chunk_size=%s, "
            "max_workers=%s, worker_type=%s)",
            GCS_CONNECT_TIMEOUT,
            GCS_READ_TIMEOUT,
            GCS_UPLOAD_TIMEOUT,
            GCS_UPLOAD_RETRY_DEADLINE,
            GCS_DOWNLOAD_RETRY_DEADLINE,
            GCS_RETRY_ATTEMPTS,
            GCS_CHUNK_SIZE,
            GCS_SERIAL_CHUNK_SIZE,
            GCS_PARALLEL_UPLOAD_ENABLED,
            GCS_PARALLEL_DOWNLOAD_ENABLED,
            GCS_PARALLEL_THRESHOLD,
            GCS_PARALLEL_MAX_BYTES,
            GCS_UPLOAD_FALLBACK_ENABLED,
            GCS_UPLOAD_FALLBACK_CHUNK_SIZE,
            GCS_MAX_WORKERS,
            GCS_TRANSFER_WORKER_TYPE,
        )

        # Increase connection pool size
        try:
            from urllib3.util.retry import Retry
            from requests.adapters import HTTPAdapter

            adapter = HTTPAdapter(
                pool_connections=100,
                pool_maxsize=100,
                max_retries=Retry(total=3, backoff_factor=1, status_forcelist=[500, 502, 503, 504])
            )
            self.client._http.mount("https://", adapter)
            self.client._http.mount("http://", adapter)
        except Exception as e:
            logger.warning(f"[GCS] Failed to tune connection pool: {e}")

    def _configure_signing_credentials(self) -> None:
        """Prefer direct signing creds, otherwise use IAM SignBlob via impersonation."""
        explicit_email = settings.storage.gcs_signing_service_account_email
        base_email = getattr(self.credentials, "service_account_email", "") or getattr(self.credentials, "signer_email", "")
        self.signing_service_account_email = explicit_email or base_email

        if isinstance(self.credentials, google_auth_credentials.Signing):
            self.signing_credentials = self.credentials
            if not self.signing_service_account_email:
                self.signing_service_account_email = getattr(self.credentials, "signer_email", "")
            logger.info(
                "[GCS] Using direct signing credentials for %s",
                self.signing_service_account_email or "configured service account",
            )
            return

        if self.signing_service_account_email:
            self.signing_credentials = impersonated_credentials.Credentials(
                source_credentials=self.credentials,
                target_principal=self.signing_service_account_email,
                target_scopes=["https://www.googleapis.com/auth/devstorage.read_write"],
                lifetime=900,
            )
            logger.info(
                "[GCS] Using IAM signing credentials for %s",
                self.signing_service_account_email,
            )
            return

        logger.warning(
            "[GCS] No signing-capable service account email detected; signed URL generation may fail."
        )

    def _build_signed_url(self, bucket: str, key: str, **signing_params) -> str:
        """Generate a signed URL using either direct key material or IAM-based signing."""
        bucket_obj = self.client.bucket(bucket)
        blob = bucket_obj.blob(key)

        if self.signing_credentials is not None:
            return blob.generate_signed_url(
                credentials=self.signing_credentials,
                service_account_email=self.signing_service_account_email or None,
                **signing_params,
            )

        return blob.generate_signed_url(**signing_params)

    def _get_auth_headers(self) -> Dict[str, str]:
        try:
            if not self.credentials.valid:
                self.credentials.refresh(GoogleAuthRequest())
            return {"Authorization": f"Bearer {self.credentials.token}"}
        except Exception as e:
            logger.error(f"[GCS] Failed to refresh credentials for auth headers: {e}")
            raise RuntimeError(f"GCS credential refresh failed: {e}") from e

    @retry(
        stop=stop_after_attempt(GCS_RETRY_ATTEMPTS),
        wait=wait_exponential(multiplier=1, min=GCS_RETRY_WAIT_MIN, max=GCS_RETRY_WAIT_MAX),
        retry=retry_if_exception_type(GCS_RETRYABLE_EXCEPTIONS),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        reraise=True,
    )
    async def upload_file_from_path(self, source_path: str, bucket: str, key: str) -> None:
        """Upload a local file to GCS with retries.

        Large uploads normally use transfer_manager for throughput. In local
        Docker/WSL development, that can be disabled with
        GCS_PARALLEL_UPLOAD_ENABLED=false so GCS uses a single resumable stream
        with larger timeouts instead of spawning multiple upload workers.
        """
        logger.debug(f"[GCS] upload_file_from_path: source={source_path}, gs://{bucket}/{key}")
        bucket_obj = self.client.bucket(bucket)
        blob = bucket_obj.blob(key)

        file_size = os.path.getsize(source_path)
        upload_started_at = time.monotonic()
        upload_mode = "simple"
        serial_upload_chunk_size = self._serial_upload_chunk_size()
        try:
            if self._should_use_parallel_upload(file_size):
                upload_mode = "parallel_chunks"
                logger.info(f"[GCS] Large file detected ({file_size / 1024 / 1024:.2f} MiB). Using parallel upload.")
                # XML Multipart Upload requires a chunk size of at least 5 MiB.
                # transfer_manager uses a thread pool by default.
                await asyncio.to_thread(
                    transfer_manager.upload_chunks_concurrently,
                    source_path,
                    blob,
                    chunk_size=GCS_CHUNK_SIZE,
                    deadline=GCS_UPLOAD_RETRY_DEADLINE,
                    worker_type=GCS_TRANSFER_WORKER_TYPE,
                    max_workers=GCS_MAX_WORKERS,
                    timeout=GCS_UPLOAD_REQUEST_TIMEOUT,
                    retry=GCS_UPLOAD_RETRY,
                )
            else:
                if (
                    GCS_PARALLEL_UPLOAD_ENABLED
                    and file_size >= GCS_PARALLEL_THRESHOLD
                    and GCS_PARALLEL_MAX_BYTES > 0
                    and file_size > GCS_PARALLEL_MAX_BYTES
                ):
                    logger.info(
                        "gcs_parallel_upload_skipped",
                        source_path=source_path,
                        storage_path=f"gs://{bucket}/{key}",
                        size_bytes=file_size,
                        parallel_threshold_bytes=GCS_PARALLEL_THRESHOLD,
                        parallel_max_bytes=GCS_PARALLEL_MAX_BYTES,
                        reason="file_size_above_parallel_max",
                    )
                if file_size >= GCS_RESUMABLE_CHUNK_THRESHOLD:
                    upload_mode = "serial_resumable_chunks"
                    blob.chunk_size = serial_upload_chunk_size
                    logger.info(
                        "[GCS] Chunked resumable upload enabled for %.2f MiB file "
                        "(chunk_size=%.2f MiB, configured_chunk_size=%.2f MiB).",
                        file_size / 1024 / 1024,
                        serial_upload_chunk_size / 1024 / 1024,
                        GCS_SERIAL_CHUNK_SIZE / 1024 / 1024,
                    )
                await asyncio.to_thread(
                    blob.upload_from_filename,
                    source_path,
                    timeout=GCS_UPLOAD_REQUEST_TIMEOUT,
                    retry=GCS_UPLOAD_RETRY,
                )
        except Exception as exc:
            logger.warning(
                "gcs_upload_failed",
                source_path=source_path,
                storage_path=f"gs://{bucket}/{key}",
                size_bytes=file_size,
                mode=upload_mode,
                elapsed_ms=round((time.monotonic() - upload_started_at) * 1000, 2),
                error=str(exc),
            )
            if self._should_attempt_upload_fallback(
                file_size=file_size,
                upload_mode=upload_mode,
            ):
                fallback_started_at = time.monotonic()
                fallback_blob = bucket_obj.blob(key)
                fallback_blob.chunk_size = GCS_UPLOAD_FALLBACK_CHUNK_SIZE
                logger.warning(
                    "gcs_upload_fallback_started",
                    source_path=source_path,
                    storage_path=f"gs://{bucket}/{key}",
                    size_bytes=file_size,
                    failed_mode=upload_mode,
                    failed_chunk_size_bytes=GCS_CHUNK_SIZE if upload_mode == "parallel_chunks" else (
                        serial_upload_chunk_size if upload_mode == "serial_resumable_chunks" else None
                    ),
                    fallback_mode="serial_resumable_chunks_fallback",
                    fallback_chunk_size_bytes=GCS_UPLOAD_FALLBACK_CHUNK_SIZE,
                    original_error=str(exc),
                )
                try:
                    await asyncio.to_thread(
                        fallback_blob.upload_from_filename,
                        source_path,
                        timeout=GCS_UPLOAD_REQUEST_TIMEOUT,
                        retry=GCS_UPLOAD_RETRY,
                    )
                except Exception as fallback_exc:
                    logger.warning(
                        "gcs_upload_fallback_failed",
                        source_path=source_path,
                        storage_path=f"gs://{bucket}/{key}",
                        size_bytes=file_size,
                        failed_mode=upload_mode,
                        fallback_mode="serial_resumable_chunks_fallback",
                        fallback_chunk_size_bytes=GCS_UPLOAD_FALLBACK_CHUNK_SIZE,
                        fallback_elapsed_ms=round((time.monotonic() - fallback_started_at) * 1000, 2),
                        total_elapsed_ms=round((time.monotonic() - upload_started_at) * 1000, 2),
                        original_error=str(exc),
                        error=str(fallback_exc),
                    )
                    raise fallback_exc from exc

                elapsed = max(time.monotonic() - upload_started_at, 0.001)
                fallback_elapsed = max(time.monotonic() - fallback_started_at, 0.001)
                logger.info(
                    "gcs_upload_finished",
                    source_path=source_path,
                    storage_path=f"gs://{bucket}/{key}",
                    size_bytes=file_size,
                    mode="serial_resumable_chunks_fallback",
                    failed_mode=upload_mode,
                    chunk_size_bytes=GCS_UPLOAD_FALLBACK_CHUNK_SIZE,
                    max_workers=None,
                    worker_type=None,
                    fallback_elapsed_ms=round(fallback_elapsed * 1000, 2),
                    elapsed_ms=round(elapsed * 1000, 2),
                    upload_speed_mb_s=round((file_size / 1024 / 1024) / elapsed, 2),
                )
                return
            raise

        elapsed = max(time.monotonic() - upload_started_at, 0.001)
        logger.info(
            "gcs_upload_finished",
            source_path=source_path,
            storage_path=f"gs://{bucket}/{key}",
            size_bytes=file_size,
            mode=upload_mode,
            chunk_size_bytes=GCS_CHUNK_SIZE if upload_mode == "parallel_chunks" else (
                serial_upload_chunk_size if upload_mode == "serial_resumable_chunks" else None
            ),
            max_workers=GCS_MAX_WORKERS if upload_mode == "parallel_chunks" else None,
            worker_type=GCS_TRANSFER_WORKER_TYPE if upload_mode == "parallel_chunks" else None,
            elapsed_ms=round(elapsed * 1000, 2),
            upload_speed_mb_s=round((file_size / 1024 / 1024) / elapsed, 2),
        )

    def _should_use_parallel_upload(self, file_size: int) -> bool:
        if not GCS_PARALLEL_UPLOAD_ENABLED:
            return False
        if file_size < GCS_PARALLEL_THRESHOLD:
            return False
        if GCS_PARALLEL_MAX_BYTES > 0 and file_size > GCS_PARALLEL_MAX_BYTES:
            return False
        return True

    def _should_attempt_upload_fallback(self, *, file_size: int, upload_mode: str) -> bool:
        if not GCS_UPLOAD_FALLBACK_ENABLED:
            return False
        if file_size < GCS_RESUMABLE_CHUNK_THRESHOLD:
            return False
        if GCS_UPLOAD_FALLBACK_CHUNK_SIZE <= 0:
            return False
        if upload_mode == "parallel_chunks":
            return True
        if upload_mode != "serial_resumable_chunks":
            return False
        return self._serial_upload_chunk_size() > GCS_UPLOAD_FALLBACK_CHUNK_SIZE

    def _serial_upload_chunk_size(self) -> int:
        if (
            GCS_UPLOAD_FALLBACK_ENABLED
            and GCS_UPLOAD_FALLBACK_CHUNK_SIZE > 0
            and GCS_UPLOAD_FALLBACK_CHUNK_SIZE < GCS_SERIAL_CHUNK_SIZE
        ):
            return GCS_UPLOAD_FALLBACK_CHUNK_SIZE
        return GCS_SERIAL_CHUNK_SIZE

    @retry(
        stop=stop_after_attempt(GCS_RETRY_ATTEMPTS),
        wait=wait_exponential(multiplier=1, min=GCS_RETRY_WAIT_MIN, max=GCS_RETRY_WAIT_MAX),
        retry=retry_if_exception_type(GCS_RETRYABLE_EXCEPTIONS),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        reraise=True,
    )
    async def get_download_url(self, bucket: str, key: str, filename: str) -> str:
        """Generate a signed GET URL for downloading a file."""
        signing_params = {
            "version": "v4",
            "expiration": datetime.timedelta(minutes=15),
            "method": "GET",
            "response_disposition": f'attachment; filename="{filename}"'
        }
        return await asyncio.to_thread(self._build_signed_url, bucket, key, **signing_params)

    async def download_file(self, bucket: str, key: str, start: Optional[int] = None, end: Optional[int] = None) -> bytes:
        """Download file content as bytes."""
        bucket_obj = self.client.bucket(bucket)
        blob = bucket_obj.blob(key)
        return await asyncio.to_thread(
            blob.download_as_bytes,
            start=start,
            end=end,
            timeout=GCS_REQUEST_TIMEOUT,
            retry=GCS_DOWNLOAD_RETRY,
        )

    @retry(
        stop=stop_after_attempt(GCS_RETRY_ATTEMPTS),
        wait=wait_exponential(multiplier=1, min=GCS_RETRY_WAIT_MIN, max=GCS_RETRY_WAIT_MAX),
        retry=retry_if_exception_type(GCS_RETRYABLE_EXCEPTIONS),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        reraise=True,
    )
    async def download_file_to_path(self, bucket: str, key: str, destination_path: str) -> None:
        """Download file from GCS directly to disk, using parallel chunks for large files."""
        bucket_obj = self.client.bucket(bucket)
        blob = bucket_obj.blob(key)
        download_started_at = time.monotonic()
        download_mode = "simple"
        blob_size = 0

        def _download_sync():
            nonlocal blob_size, download_mode
            blob.reload(timeout=GCS_REQUEST_TIMEOUT, retry=GCS_DOWNLOAD_RETRY)
            blob_size = int(blob.size or 0)
            if blob.size and blob.size >= GCS_PARALLEL_THRESHOLD and GCS_PARALLEL_DOWNLOAD_ENABLED:
                download_mode = "parallel_chunks"
                logger.info(f"[GCS] Large blob detected ({blob.size / 1024 / 1024:.2f} MiB). Using parallel download.")
                transfer_manager.download_chunks_concurrently(
                    blob,
                    destination_path,
                    chunk_size=GCS_CHUNK_SIZE,
                    download_kwargs={
                        "timeout": GCS_REQUEST_TIMEOUT,
                        "retry": GCS_DOWNLOAD_RETRY,
                    },
                    deadline=GCS_DOWNLOAD_RETRY_DEADLINE,
                    worker_type=GCS_TRANSFER_WORKER_TYPE,
                    max_workers=GCS_MAX_WORKERS,
                )
            else:
                if blob.size and blob.size >= GCS_PARALLEL_THRESHOLD:
                    download_mode = "serial_chunks"
                    blob.chunk_size = GCS_CHUNK_SIZE
                    logger.info(
                        "[GCS] Large blob detected (%.2f MiB). Using serial download "
                        "(parallel download disabled).",
                        blob.size / 1024 / 1024,
                    )
                blob.download_to_filename(
                    destination_path,
                    timeout=GCS_REQUEST_TIMEOUT,
                    retry=GCS_DOWNLOAD_RETRY,
                )

        try:
            await asyncio.to_thread(_download_sync)
        except gcp_exceptions.NotFound:
            raise FileNotFoundError(f"File not found in GCS: gs://{bucket}/{key}")
        except Exception as exc:
            logger.warning(
                "gcs_download_failed",
                storage_path=f"gs://{bucket}/{key}",
                destination_path=destination_path,
                size_bytes=blob_size,
                mode=download_mode,
                elapsed_ms=round((time.monotonic() - download_started_at) * 1000, 2),
                error=str(exc),
            )
            raise

        elapsed = max(time.monotonic() - download_started_at, 0.001)
        logger.info(
            "gcs_download_finished",
            storage_path=f"gs://{bucket}/{key}",
            destination_path=destination_path,
            size_bytes=blob_size,
            mode=download_mode,
            chunk_size_bytes=GCS_CHUNK_SIZE if download_mode in {"parallel_chunks", "serial_chunks"} else None,
            max_workers=GCS_MAX_WORKERS if download_mode == "parallel_chunks" else None,
            worker_type=GCS_TRANSFER_WORKER_TYPE if download_mode == "parallel_chunks" else None,
            elapsed_ms=round(elapsed * 1000, 2),
            download_speed_mb_s=round((blob_size / 1024 / 1024) / elapsed, 2),
        )

    async def file_exists(self, bucket: str, key: str) -> bool:
        """Check if file exists on GCS."""
        bucket_obj = self.client.bucket(bucket)
        blob = bucket_obj.blob(key)
        return await asyncio.to_thread(blob.exists)


    @retry(
        stop=stop_after_attempt(GCS_RETRY_ATTEMPTS),
        wait=wait_exponential(multiplier=1, min=GCS_RETRY_WAIT_MIN, max=GCS_RETRY_WAIT_MAX),
        retry=retry_if_exception_type(GCS_RETRYABLE_EXCEPTIONS),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        reraise=True,
    )
    async def delete_file(self, bucket: str, key: str) -> None:
        """Delete a single file."""
        bucket_obj = self.client.bucket(bucket)
        blob = bucket_obj.blob(key)
        try:
            await asyncio.to_thread(blob.delete)
        except gcp_exceptions.NotFound:
            raise FileNotFoundError(f"File not found in GCS: gs://{bucket}/{key}")

    @retry(
        stop=stop_after_attempt(GCS_RETRY_ATTEMPTS),
        wait=wait_exponential(multiplier=1, min=GCS_RETRY_WAIT_MIN, max=GCS_RETRY_WAIT_MAX),
        retry=retry_if_exception_type(GCS_RETRYABLE_EXCEPTIONS),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        reraise=True,
    )
    async def delete_objects(self, bucket: str, keys: List[str]) -> None:
        """Bulk delete objects using batching."""
        if not keys:
            return
        bucket_obj = self.client.bucket(bucket)
        blobs = [bucket_obj.blob(key) for key in keys]
        await asyncio.to_thread(bucket_obj.delete_blobs, blobs)

    async def list_objects(self, bucket: str, prefix: str) -> List[str]:
        """List object keys matching a prefix."""
        bucket_obj = self.client.bucket(bucket)
        def _list():
            return [b.name for b in bucket_obj.list_blobs(prefix=prefix)]
        return await asyncio.to_thread(_list)

    @retry(
        stop=stop_after_attempt(GCS_RETRY_ATTEMPTS),
        wait=wait_exponential(multiplier=1, min=GCS_RETRY_WAIT_MIN, max=GCS_RETRY_WAIT_MAX),
        retry=retry_if_exception_type(GCS_RETRYABLE_EXCEPTIONS),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        reraise=True,
    )
    async def copy_file(self, source_bucket: str, source_key: str, dest_bucket: str, dest_key: str) -> None:
        """Copy a file using Rewrite API (Server-side)."""
        s_bucket = self.client.bucket(source_bucket)
        s_blob = s_bucket.blob(source_key)
        d_bucket = self.client.bucket(dest_bucket)
        d_blob = d_bucket.blob(dest_key)

        def _copy_sync():
            token, _, _ = d_blob.rewrite(s_blob)
            while token is not None:
                token, _, _ = d_blob.rewrite(s_blob, token=token)

        await asyncio.to_thread(_copy_sync)

    def get_file_stream(self, bucket: str, key: str):
        """Return a synchronous file-like stream object."""
        bucket_obj = self.client.bucket(bucket)
        blob = bucket_obj.blob(key)
        return blob.open("rb")

    # --- Resumable Upload Methods ---

    @retry(
        stop=stop_after_attempt(GCS_RETRY_ATTEMPTS),
        wait=wait_exponential(multiplier=1, min=GCS_RETRY_WAIT_MIN, max=GCS_RETRY_WAIT_MAX),
        retry=retry_if_exception_type(GCS_RETRYABLE_EXCEPTIONS),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        reraise=True,
    )
    async def initiate_resumable_upload(
        self,
        bucket: str,
        key: str,
        content_type: str,
        size_bytes: int,
        origin: Optional[str] = None,
        client: Optional[httpx.AsyncClient] = None
    ) -> str:
        """Initiate GCS resumable upload via JSON API."""
        import json

        url = f"https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o?uploadType=resumable"

        headers = self._get_auth_headers()
        headers["X-Upload-Content-Type"] = content_type
        headers["X-Upload-Content-Length"] = str(size_bytes)
        headers["Content-Type"] = "application/json; charset=UTF-8"

        if origin:
            headers["Origin"] = origin

        body = json.dumps({"name": key})

        if client:
            resp = await client.post(url, headers=headers, content=body)
            return self._handle_resumable_resp(resp, bucket, key)
        else:
            async with httpx.AsyncClient(timeout=30.0) as local_client:
                resp = await local_client.post(url, headers=headers, content=body)
                return self._handle_resumable_resp(resp, bucket, key)

    def _handle_resumable_resp(self, resp: httpx.Response, bucket: str, key: str) -> str:
        if resp.status_code != 200:
            logger.error(f"[GCS] Failed to initiate resumable upload: {resp.status_code} - {resp.text}")
            if resp.status_code == 403:
                raise GCSResumableUploadError(
                    status_code=502,
                    code="GCS_RESUMABLE_UPLOAD_FORBIDDEN",
                    user_message="Preprocessing failed. Please try again or contact support.",
                )
            raise GCSResumableUploadError(
                status_code=502,
                code="GCS_RESUMABLE_UPLOAD_FAILED",
                user_message="Preprocessing failed. Please try again or contact support.",
            )

        location = resp.headers.get("Location")
        if not location:
            raise GCSResumableUploadError(
                status_code=502,
                code="GCS_RESUMABLE_UPLOAD_MISSING_LOCATION",
                user_message="Preprocessing failed. Please try again or contact support.",
            )

        logger.info(f"[GCS] Initiated resumable upload for gs://{bucket}/{key}. Session URL obtained.")
        return location

    @retry(
        stop=stop_after_attempt(GCS_RETRY_ATTEMPTS),
        wait=wait_exponential(multiplier=1, min=GCS_RETRY_WAIT_MIN, max=GCS_RETRY_WAIT_MAX),
        retry=retry_if_exception_type(GCS_RETRYABLE_EXCEPTIONS),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        reraise=True,
    )
    async def query_resumable_offset(self, resumable_uri: str) -> int:
        """Query GCS for resumable session progress."""
        # RESUME QUERY: Must be an empty PUT with Content-Range and Content-Length: 0
        # For XML-originated sessions, Authorization is also mandatory.
        headers = {
            "Content-Range": "bytes */*",
            "Content-Length": "0"
        }
        
        # Add Authorization defensively (handles both XML and JSON session URIs)
        headers.update(self._get_auth_headers())

        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.put(resumable_uri, headers=headers)
            
            # 308 Resume Incomplete
            if resp.status_code == 308:
                range_header = resp.headers.get("Range", "")
                if range_header:
                    # Format: "bytes=0-42"
                    try:
                        return int(range_header.split("-")[1]) + 1
                    except (IndexError, ValueError):
                        return 0
                return 0
            
            # 200/201: Already complete
            if resp.status_code in [200, 201]:
                return -1
                
            logger.error(f"[GCS] Resumable query failed: {resp.status_code} - {resp.text}")
            raise ValueError(f"GCS resumable query failed: {resp.status_code}")
