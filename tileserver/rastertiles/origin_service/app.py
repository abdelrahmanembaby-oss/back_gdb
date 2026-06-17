import os
from pathlib import PurePosixPath
from typing import Annotated

import numpy.ma as ma
import rasterio
from fastapi import Depends, FastAPI, HTTPException, Path, Request
from fastapi.middleware.cors import CORSMiddleware
from google.auth import default as google_auth_default
from google.auth.transport.requests import Request as GoogleAuthRequest
from rio_tiler.constants import WGS84_CRS
from titiler.core.algorithm import algorithms as _default_algorithms
from titiler.core.dependencies import CoordCRSParams
from titiler.core.factory import TilerFactory
from rio_tiler.io import COGReader
from rio_tiler.models import ImageData
from titiler.core.models.responses import Point
from titiler.core.resources.responses import JSONResponse


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "t", "yes", "y", "on"}


class Settings:
    def __init__(self) -> None:
        self.cog_bucket = os.getenv("COG_BUCKET", "").strip()
        self.cog_prefix = os.getenv("COG_PREFIX", "").strip("/")
        self.default_suffix = os.getenv("COG_DEFAULT_SUFFIX", ".tif")
        self.allowed_extensions = tuple(
            ext.strip().lower()
            for ext in os.getenv("COG_ALLOWED_EXTENSIONS", ".tif,.tiff,.vrt").split(",")
            if ext.strip()
        )
        self.cache_control = os.getenv("TILE_CACHE_CONTROL", "public, max-age=3600")
        self.debug_perf = _as_bool(os.getenv("DEBUG_PERF_ENABLED"), default=False)
        self.gcs_use_adc_token = _as_bool(os.getenv("GCS_USE_ADC_TOKEN"), default=True)
        self.gcs_oauth_scope = os.getenv(
            "GCS_OAUTH_SCOPE", "https://www.googleapis.com/auth/devstorage.read_only"
        )
        self.cors_allowed_origins = tuple(
            origin.strip()
            for origin in os.getenv(
                "CORS_ALLOWED_ORIGINS", "https://dev.main.com,http://localhost:5173"
            ).split(",")
            if origin.strip()
        )

        # Tuned defaults for remote COG streaming from GCS.
        self.gdal_env = {
            "GDAL_DISABLE_READDIR_ON_OPEN": os.getenv(
                "GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR"
            ),
            "VSI_CACHE": os.getenv("VSI_CACHE", "TRUE"),
            "VSI_CACHE_SIZE": os.getenv("VSI_CACHE_SIZE", "50000000"),
            "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": os.getenv(
                "CPL_VSIL_CURL_ALLOWED_EXTENSIONS", ".tif,.tiff,.ovr,.vrt"
            ),
            "GDAL_HTTP_MULTIPLEX": os.getenv("GDAL_HTTP_MULTIPLEX", "YES"),
            "GDAL_HTTP_VERSION": os.getenv("GDAL_HTTP_VERSION", "2"),
            "CPL_VSIL_CURL_USE_HEAD": os.getenv("CPL_VSIL_CURL_USE_HEAD", "NO"),
            "CPL_MACHINE_IS_GCE": os.getenv("CPL_MACHINE_IS_GCE", "YES"),
        }


settings = Settings()

if not settings.cog_bucket:
    raise RuntimeError(
        "COG_BUCKET is required. Set it from Secret Manager on Cloud Run deployment."
    )

app = FastAPI(title="rtiles-origin", version="1.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(settings.cors_allowed_origins),
    allow_credentials=False,
    allow_methods=["GET", "HEAD", "OPTIONS"],
    allow_headers=["*", "x-api-key"],
    expose_headers=[
        "cache-control",
        "content-type",
        "etag",
        "last-modified",
        "x-request-id",
        "x-debug-origin-latency-ms",
        "x-debug-cog-uri",
    ],
)

_google_auth_request = GoogleAuthRequest()
_adc_credentials = None


def _get_gcs_access_token() -> str:
    global _adc_credentials
    if _adc_credentials is None:
        _adc_credentials, _ = google_auth_default(scopes=[settings.gcs_oauth_scope])
    if not _adc_credentials.valid:
        _adc_credentials.refresh(_google_auth_request)
    if not _adc_credentials.token:
        raise RuntimeError("ADC token acquisition returned empty token.")
    return str(_adc_credentials.token)


def _normalize_relative_path(relative_path: str) -> str:
    cleaned = relative_path.strip().strip("/")
    if not cleaned:
        raise HTTPException(status_code=400, detail="COG path is required")

    path_obj = PurePosixPath(cleaned)
    if any(part in {"", ".", ".."} for part in path_obj.parts):
        raise HTTPException(status_code=400, detail="Invalid COG path")

    normalized = str(path_obj)
    normalized_lower = normalized.lower()
    if not normalized_lower.endswith(settings.allowed_extensions):
        normalized = f"{normalized}{settings.default_suffix}"

    if settings.cog_prefix:
        normalized = f"{settings.cog_prefix}/{normalized}"

    return normalized


def _build_gs_uri(relative_path: str) -> str:
    object_path = _normalize_relative_path(relative_path)
    return f"gs://{settings.cog_bucket}/{object_path}"


def _cog_path_dependency(request: Request) -> str:
    """Extract COG path from URL and return full gs:// URI."""
    cog_path = request.path_params.get("cog_path")
    if not cog_path:
        raise HTTPException(status_code=400, detail="Missing COG path in URL")

    return _build_gs_uri(cog_path)


# --- TiTiler Integration ---

class AuthenticatedTilerFactory(TilerFactory):
    """Factory that injects GCS auth tokens into the environment."""

    def __post_init__(self):
        # We wrap the underlying reader calls to inject GDAL environment
        super().__post_init__()

    def point(self):
        @self.router.get(
            "/point/{lon},{lat}",
            response_model=Point,
            response_class=JSONResponse,
            responses={200: {"description": "Return a value for a point"}},
            operation_id=f"{self.operation_prefix}getDataForPoint",
        )
        def point(
            lon: Annotated[float, Path(description="Longitude")],
            lat: Annotated[float, Path(description="Latitude")],
            src_path=Depends(self.path_dependency),
            reader_params=Depends(self.reader_dependency),
            coord_crs=Depends(CoordCRSParams),
            layer_params=Depends(self.layer_dependency),
            dataset_params=Depends(self.dataset_dependency),
            post_process=Depends(self.process_dependency),
            env=Depends(self.environment_dependency),
        ):
            """Get Point value for a dataset, including algorithm post-processing."""
            with rasterio.Env(**env):
                with self.reader(src_path, **reader_params.as_dict()) as src_dst:
                    pts = src_dst.point(
                        lon,
                        lat,
                        coord_crs=coord_crs or WGS84_CRS,
                        **layer_params.as_dict(),
                        **dataset_params.as_dict(),
                    )

            band_names = pts.band_names
            band_descriptions = pts.band_descriptions
            values_array = ma.MaskedArray(pts.array, copy=False)

            if post_process:
                image = ImageData(
                    values_array.reshape((values_array.shape[0], 1, 1)),
                    crs=pts.crs,
                    metadata=pts.metadata,
                    nodata=pts.nodata,
                    scales=pts.scales,
                    offsets=pts.offsets,
                    band_names=pts.band_names,
                    band_descriptions=pts.band_descriptions,
                )
                image = post_process(image)
                values_array = ma.MaskedArray(image.array, copy=False).reshape(-1)
                band_names = image.band_names
                band_descriptions = image.band_descriptions

            values = values_array.astype(object).filled(None).tolist()

            return {
                "coordinates": [lon, lat],
                "values": values,
                "band_names": band_names,
                "band_descriptions": band_descriptions,
            }

# Create the dynamic factory
tiler = AuthenticatedTilerFactory(
    reader=COGReader,
    path_dependency=_cog_path_dependency,
    process_dependency=_default_algorithms.dependency,
)

# Global middleware to inject GCS token for all TiTiler requests
@app.middleware("http")
async def inject_gcs_auth(request: Request, call_next):
    if settings.gcs_use_adc_token:
        try:
            token = _get_gcs_access_token()
            # We use a context manager for Env inside the actual route if possible,
            # but for TiTiler factory we use environment variables.
            os.environ["GS_OAUTH2_ACCESS_TOKEN"] = token
        except Exception:
            pass

    # Apply standard GDAL optimizations
    for k, v in settings.gdal_env.items():
        os.environ[k] = v

    response = await call_next(request)
    return response

# Mount TiTiler under the path-prefixed wildcard
# This handles /{cog_path}/tiles, /{cog_path}/info, /{cog_path}/statistics, etc.
app.include_router(tiler.router, prefix="/{cog_path:path}", tags=["tiles"])


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok", "service": "origin"}
