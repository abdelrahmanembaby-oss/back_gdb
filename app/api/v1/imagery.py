"""
Imagery Search API Router
AWS/S3-only imagery workflow:
  - AWS STAC search (Landsat + Sentinel)
  - S3 proxy download for COG assets
"""
import os
import httpx
import time
import json
from urllib.parse import quote, unquote, urlparse
from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from typing import Optional, List

router = APIRouter(tags=["imagery"])
_GEOCODE_CACHE_TTL_SECONDS = 300
_GEOCODE_CACHE_MAX_ITEMS = 200
_geocode_cache: dict[str, tuple[float, list[dict]]] = {}

# Our own API base URL (used to build absolute browse/download proxy URLs)
_API_BASE_URL = os.environ.get("API_BASE_URL", "http://localhost:8000").rstrip("/")

# ─── STAC API on AWS (Element84 Earth Search) ────────────────────────────────
STAC_API_URL = "https://earth-search.aws.element84.com/v1"
STAC_LANDSAT_COLLECTION_L2 = "landsat-c2-l2"
STAC_LANDSAT_COLLECTION_L1 = "landsat-c2-l1"
LEGACY_LANDSAT_STAC_API_URL = "https://landsatlook.usgs.gov/stac-server"
LEGACY_LANDSAT_COLLECTION_L2 = "landsat-c2l2-sr"
LEGACY_LANDSAT_COLLECTION_L1 = "landsat-c2l1"

SENTINEL_COLLECTION_L2A = "sentinel-2-l2a"
SENTINEL_COLLECTION_C1_L2A = "sentinel-2-c1-l2a"
SENTINEL_BUCKET = "sentinel-cogs"
SENTINEL_C1_BUCKET = "e84-earth-search-sentinel-data"

_PLATFORM_MAP = {
    "LANDSAT_4": "landsat-4", "LANDSAT_5": "landsat-5",
    "LANDSAT_7": "landsat-7", "LANDSAT_8": "landsat-8",
    "LANDSAT_9": "landsat-9",
}

# Platforms that primarily use Level-1 collection data
# NOTE: Element84's landsat-c2-l2 collection includes Landsat 4 and 5 data
# as Level-2 products, so we generally prefer L2 now.
_L1_ONLY_PLATFORMS = set()

def _stac_collection_for_platform(platform: str) -> str:
    """Return the correct STAC collection for a given platform string."""
    # For Element84 AWS STAC, Landsat 4, 5, 7, 8, 9 are all in landsat-c2-l2.
    # We only fall back to L1 if specifically needed, but for general search L2 is better.
    return STAC_LANDSAT_COLLECTION_L2


def _stac_href_to_s3_key(href: str) -> Optional[str]:
    """Extract a usgs-landsat S3 key from STAC asset href values."""
    if not href:
        return None
    return _extract_s3_key_from_href(href, "usgs-landsat")


def _extract_s3_key_from_href(href: str, bucket: str) -> Optional[str]:
    """Extract object key for a specific bucket from s3:// or https:// style URLs."""
    if not href:
        return None

    s3_prefix = f"s3://{bucket}/"
    if href.startswith(s3_prefix):
        return href.replace(s3_prefix, "", 1)

    parsed = urlparse(href)
    netloc = parsed.netloc.lower()
    path = unquote(parsed.path.lstrip("/"))

    # Virtual-hosted style: <bucket>.s3.<region>.amazonaws.com/<key>
    if netloc.startswith(f"{bucket}.s3."):
        return path or None

    # Path style: s3.<region>.amazonaws.com/<bucket>/<key>
    path_bucket_prefix = f"{bucket}/"
    if "amazonaws.com" in netloc and path.startswith(path_bucket_prefix):
        return path[len(path_bucket_prefix):] or None

    return None


def _stac_href_to_sentinel_s3_key(href: str) -> Optional[str]:
    """Extract a Sentinel-2 S3 key from known Earth Search href formats."""
    return (
        _extract_s3_key_from_href(href, SENTINEL_BUCKET)
        or _extract_s3_key_from_href(href, SENTINEL_C1_BUCKET)
    )


def _normalize_sensor(sensor: Optional[str], dataset: Optional[str]) -> str:
    """Normalize the search target sensor without breaking existing requests."""
    value = (sensor or "").strip().lower()
    if value in {"sentinel", "sentinel-2", "s2"}:
        return "sentinel"
    if value == "landsat":
        return "landsat"
    if "sentinel" in (dataset or "").lower():
        return "sentinel"
    return "landsat"


def _extract_stac_next_cursor(payload: dict) -> Optional[str]:
    """Extract STAC next-page link if available."""
    links = payload.get("links", []) if isinstance(payload, dict) else []
    for link in links:
        if link.get("rel") == "next" and link.get("href"):
            # Some STAC APIs (like Element84) use POST for the 'next' link
            # with a specific body. If so, we bundle it into a JSON string
            # so the frontend can pass it back as the pageCursor.
            if link.get("method") == "POST" and link.get("body"):
                return json.dumps({
                    "url": link["href"],
                    "method": "POST",
                    "body": link["body"]
                })
            return str(link["href"])
    return None


def _is_allowed_cursor_url(cursor_url: str, allowed_base_url: str) -> bool:
    """Guard cursor pagination URL to prevent arbitrary outbound requests."""
    try:
        parsed_cursor = urlparse(cursor_url)
        parsed_base = urlparse(allowed_base_url)
        return (
            parsed_cursor.scheme in {"http", "https"}
            and parsed_cursor.netloc == parsed_base.netloc
        )
    except Exception:
        return False




# ─── Request / Response Models ───────────────────────────────────────────────
class SearchRequest(BaseModel):
    south: float
    north: float
    west: float
    east: float
    startDate: str
    endDate: str
    maxCloudCover: float = 100
    dataset: Optional[str] = None
    maxResults: int = 50
    provider: str = "aws"
    collection: str = ""
    sensor: str = "landsat"
    satellite: Optional[str] = None
    pageCursor: Optional[str] = None       # STAC next-link based pagination token


class SpatialBounds(BaseModel):
    north: float = 0
    south: float = 0
    east: float = 0
    west: float = 0


class ImageryResult(BaseModel):
    entityId: str
    displayId: str
    acquisitionDate: str
    cloudCover: float
    browseUrl: Optional[str] = None
    spatialBounds: SpatialBounds
    sensor: str
    dataset: str
    provider: str = "aws"


class SearchResponse(BaseModel):
    results: List[ImageryResult] = []
    totalHits: int = 0
    nextCursor: Optional[str] = None
    hasMore: bool = False
    error: Optional[str] = None


# ─── Download models ─────────────────────────────────────────────────────────
class DownloadRequest(BaseModel):
    entityId: str
    dataset: str = "landsat_ot_c2_l2"
    provider: str = "aws"


class DownloadItem(BaseModel):
    url: str
    productName: str
    filesize: Optional[int] = None
    headers: Optional[dict] = None


class DownloadResponse(BaseModel):
    downloads: List[DownloadItem] = []
    error: Optional[str] = None


# ═════════════════════════════════════════════════════════════════════════════
#  Imagery Ingest — download + COG conversion into user storage
# ═════════════════════════════════════════════════════════════════════════════
from uuid import UUID as _UUID
from fastapi import Depends
from sqlalchemy import select as _select
from app.api.v1.auth import get_current_user
from app.models.user import User
from app.models.session import Session
from app.models.files import Asset, AssetStatus
from app.services.database import database_service
from app.services.assets.service import asset_service
from app.constants.assets import AssetKind


class IngestBandItem(BaseModel):
    node_path: str = Field(..., description="Band path identifier (S3 key), or 'full'")
    band_name: Optional[str] = Field(None, description="Human-readable band name")

class ImageryIngestRequest(BaseModel):
    session_id: str = Field(..., description="UUID of the target session")
    product_id: str = Field(..., description="entityId of the product")
    product_name: str = Field(..., description="Human-readable product name / displayId")
    dataset: str = Field(..., description="Dataset identifier")
    provider: str = Field("aws", description="'aws'")
    mode: str = Field("full", description="'full', 'band', or 'batch'")
    node_path: Optional[str] = Field(None, description="Band path identifier for individual band mode")
    band_name: Optional[str] = Field(None, description="Human-readable band name")
    bands: Optional[list[IngestBandItem]] = Field(None, description="List of bands for batch mode")


class ImageryIngestResponse(BaseModel):
    asset_id: Optional[str] = None
    asset_ids: Optional[list[str]] = None
    status: str = "processing"
    message: str = "Imagery is being downloaded and will appear in your files shortly."



@router.get("/imagery/ingest/status/{asset_id}")
async def get_ingest_status(
    asset_id: str,
    user: User = Depends(get_current_user),
):
    """Poll the current ingest status of an asset. Used by the frontend to show
    real-time progress (downloading → COG check → uploading → done)."""
    from uuid import UUID as _UUID_cls

    async with database_service.get_session_maker() as db:
        asset = await db.get(Asset, _UUID_cls(asset_id))
        if not asset or asset.user_id != user.id:
            raise HTTPException(status_code=404, detail="Asset not found")

        meta = asset.metadata_ or {}
        ingest_status = meta.get("ingest_status", "Unknown")
        asset_status = asset.status.value if hasattr(asset.status, 'value') else str(asset.status)

        # Map backend status messages to progress steps (0-100)
        progress = meta.get("ingest_progress")
        if progress is None:
            progress = 0
            if "Starting" in ingest_status:
                progress = 5
            elif "Downloading" in ingest_status:
                progress = 20
            elif "COG" in ingest_status and "uploading" not in ingest_status.lower():
                progress = 50
            elif "uploading" in ingest_status.lower() or "Upload" in ingest_status:
                progress = 75
            elif "registering" in ingest_status.lower() or "complete" in ingest_status.lower():
                progress = 95

        # If asset is fully ready, it's done
        if asset_status in ("ready", "active"):
            progress = 100
            ingest_status = "Complete ✅"
        elif asset_status == "failed":
            progress = 100
            ingest_status = meta.get("ingest_status", "Failed ❌")

        return {
            "asset_id": asset_id,
            "ingest_status": ingest_status,
            "asset_status": asset_status,
            "progress": progress,
        }


@router.post("/imagery/ingest", response_model=ImageryIngestResponse, status_code=202)
async def ingest_imagery(
    req: ImageryIngestRequest,
    user: User = Depends(get_current_user),
):
    """Accept an Earth Explorer imagery ingest request and dispatch background processing."""
    session_uuid = _UUID(req.session_id)

    async with database_service.get_session_maker() as db:
        stmt = _select(Session).where(Session.id == session_uuid, Session.deleted_at.is_(None))
        result = await db.execute(stmt)
        session_row = result.scalars().first()
        if not session_row or session_row.user_id != user.id:
            raise HTTPException(status_code=403, detail="Session not found or not owned by user")

        from app.core.execution.dispatcher import TaskDispatcher

        if req.mode == "batch" and req.bands:
            asset_ids = []
            for b in req.bands:
                display_name = b.band_name or req.product_name
                asset_name = await asset_service.ensure_unique_name(db, session_uuid, display_name)
                asset = Asset(
                    user_id=user.id,
                    session_id=session_uuid,
                    kind=AssetKind.RASTER,
                    name=asset_name,
                    status=AssetStatus.PENDING_INGEST,
                    asset_role="standalone",
                    metadata_={
                        "source": "imagery_ingest",
                        "product_name": req.product_name,
                        "provider": req.provider,
                        "dataset": req.dataset,
                        "ingest_status": "Starting background job...",
                    },
                )
                db.add(asset)
                await db.flush()
                asset_id_str = str(asset.id)
                asset_ids.append(asset_id_str)

            await db.commit()

            # Dispatch via TaskDispatcher (after commit so assets exist in DB)
            for i, b in enumerate(req.bands):
                is_full = (b.node_path == "full")
                await TaskDispatcher.dispatch(
                    session_id=req.session_id,
                    name="imagery_ui_ingest",
                    args={
                        "product_name": req.product_name,
                        "dataset": req.dataset,
                        "provider": req.provider,
                        "node_path": "" if is_full else (b.node_path or ""),
                        "tracking_asset_id": asset_ids[i],
                        "band_name": b.band_name,
                    },
                    user_id=user.id,
                    tool_display_name=f"Ingesting {b.band_name or req.product_name}",
                    is_background=True,
                )

            return ImageryIngestResponse(
                asset_ids=asset_ids,
                status="processing",
                message=f"{len(req.bands)} Selected, We're working on your data! Keep an eye on its progress in your chat storage",
            )
        else:
            # Create tracking asset for single item
            display_name = req.band_name or req.product_name
            asset_name = await asset_service.ensure_unique_name(db, session_uuid, display_name)
            asset = Asset(
                user_id=user.id,
                session_id=session_uuid,
                kind=AssetKind.RASTER,
                name=asset_name,
                status=AssetStatus.PENDING_INGEST,
                asset_role="standalone",
                metadata_={
                    "source": "imagery_ingest",
                    "product_name": req.product_name,
                    "provider": req.provider,
                    "dataset": req.dataset,
                    "ingest_status": "Starting background job...",
                },
            )
            db.add(asset)
            await db.flush()
            asset_id_str = str(asset.id)
            await db.commit()

            await TaskDispatcher.dispatch(
                session_id=req.session_id,
                name="imagery_ui_ingest",
                args={
                    "product_name": req.product_name,
                    "dataset": req.dataset,
                    "provider": req.provider,
                    "node_path": req.node_path or "",
                    "tracking_asset_id": asset_id_str,
                    "band_name": req.band_name,
                },
                user_id=user.id,
                tool_display_name=f"Ingesting {display_name}",
                is_background=True,
            )

            return ImageryIngestResponse(
                asset_id=asset_id_str,
                status="processing",
                message=f"'{display_name}' is being downloaded and processed. It will appear in your files shortly.",
            )



# ═════════════════════════════════════════════════════════════════════════════
#  Geocoding endpoint  (unchanged)
# ═════════════════════════════════════════════════════════════════════════════
class GeocodingResult(BaseModel):
    placeId: Optional[str] = None
    name: Optional[str] = None
    displayName: str
    lat: float
    lon: float
    boundingBox: List[float]  # [south, north, west, east]
    type: Optional[str] = None
    importance: float = 0.0


@router.get("/imagery/geocode", response_model=List[GeocodingResult])
async def geocode(q: str):
    """Proxy to Nominatim so the frontend avoids CORS issues."""
    query = (q or "").strip()
    if not query:
        return []

    cache_key = query.lower()
    now = time.time()
    cached = _geocode_cache.get(cache_key)
    if cached and (now - cached[0] < _GEOCODE_CACHE_TTL_SECONDS):
        return cached[1]

    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                "https://nominatim.openstreetmap.org/search",
                params={
                    "q": query,
                    "format": "json",
                    "limit": "5",
                    "bounded": "0",
                    "accept-language": "en",
                },
                headers={
                    "User-Agent": "GriidAi-App/1.0 (dev@griidai.com)",
                    "Accept-Language": "en",
                },
                timeout=10,
            )
            resp.raise_for_status()
            items = resp.json()

        results = [
            GeocodingResult(
                placeId=str(item.get("place_id")) if item.get("place_id") is not None else None,
                name=item.get("name") or ((item.get("display_name") or "").split(",")[0] or None),
                displayName=item["display_name"],
                lat=float(item["lat"]),
                lon=float(item["lon"]),
                boundingBox=[
                    float(item["boundingbox"][0]),
                    float(item["boundingbox"][1]),
                    float(item["boundingbox"][2]),
                    float(item["boundingbox"][3]),
                ],
                type=item.get("type"),
                importance=float(item.get("importance", 0) or 0),
            )
            for item in items
        ]

        _geocode_cache[cache_key] = (now, [r.model_dump() for r in results])
        if len(_geocode_cache) > _GEOCODE_CACHE_MAX_ITEMS:
            oldest_key = min(_geocode_cache, key=lambda k: _geocode_cache[k][0])
            _geocode_cache.pop(oldest_key, None)

        return results
    except httpx.HTTPStatusError as e:
        print(f"Nominatim API Error: {e.response.status_code} - {e.response.text}")
        raise HTTPException(status_code=502, detail="Error communicating with geocoding service")
    except Exception as e:
        print(f"Geocoding Error: {str(e)}")
        raise HTTPException(status_code=500, detail="Internal server error during geocoding")


# ═════════════════════════════════════════════════════════════════════════════
#  Landsat Collection 2 search via STAC API (FREE — no key needed)
# ═════════════════════════════════════════════════════════════════════════════

async def _aws_landsat_search(req: SearchRequest) -> SearchResponse:
    """Search Landsat Collection 2 imagery using the free Element84 STAC API.

    Returns results with preview URLs from STAC assets and
    S3 keys for Cloud-Optimized GeoTIFF downloads (Requester Pays).
    Landsat 4 and 5 only have Level-1 data, so we route
    them to the landsat-c2l1 STAC collection automatically.
    """
    # Determine the correct STAC collection based on the requested platform
    platform = _PLATFORM_MAP.get((req.dataset or "").upper().replace("-", "_"), "")
    collection = _stac_collection_for_platform(platform) if platform else STAC_LANDSAT_COLLECTION_L2
    print(f"DEBUG: Landsat search for dataset={req.dataset}, platform={platform}, using collection={collection}", flush=True)

    search_body: dict = {
        "collections": [collection],
        "bbox": [req.west, req.south, req.east, req.north],
        "datetime": f"{req.startDate}T00:00:00Z/{req.endDate}T23:59:59Z",
        "limit": req.maxResults,
        "sortby": [{"field": "properties.datetime", "direction": "desc"}],
    }

    if req.maxCloudCover < 100:
        search_body["query"] = {"eo:cloud_cover": {"lte": req.maxCloudCover}}

    if platform:
        search_body.setdefault("query", {})["platform"] = {"eq": platform}

    try:
        async with httpx.AsyncClient() as client:
            if req.pageCursor:
                cursor_data = None
                try:
                    cursor_data = json.loads(req.pageCursor)
                except Exception:
                    pass

                if isinstance(cursor_data, dict) and cursor_data.get("method") == "POST":
                    url = cursor_data["url"]
                    if not _is_allowed_cursor_url(url, STAC_API_URL):
                        return SearchResponse(error="Invalid AWS cursor URL.")
                    resp = await client.post(url, json=cursor_data["body"], timeout=30)
                else:
                    if not _is_allowed_cursor_url(req.pageCursor, STAC_API_URL):
                        return SearchResponse(error="Invalid AWS cursor URL.")
                    resp = await client.get(req.pageCursor, timeout=30)
            else:
                resp = await client.post(
                    f"{STAC_API_URL}/search",
                    json=search_body,
                    timeout=30,
                )
            if resp.status_code != 200:
                print(f"DEBUG: STAC search failed HTTP {resp.status_code}: {resp.text[:300]}", flush=True)
                return SearchResponse(error=f"STAC search failed with HTTP {resp.status_code}")
            data = resp.json()
    except httpx.RequestError as e:
        print(f"DEBUG: STAC search network error: {e}", flush=True)
        return SearchResponse(error=f"STAC network error: {str(e)}")

    total_hits = data.get("context", {}).get("matched") or data.get("numberMatched") or 0
    features = data.get("features", [])

    items: List[ImageryResult] = []
    for feat in features:
        props = feat.get("properties", {})
        item_id = feat.get("id", "")
        cloud_cover = float(props.get("eo:cloud_cover", 0) or 0)
        acq_date = (props.get("datetime") or "")[:10]
        bbox = feat.get("bbox", [0, 0, 0, 0])

        # Extract thumbnail URL for the card preview.
        # Priority 1: rel="thumbnail" link (if provided by upstream STAC API).
        # Priority 2: thumbnail/reduced browse asset through our S3 proxy
        #             (Requester Pays; browser cannot fetch directly).
        # Priority 3: direct href as last fallback.
        assets = feat.get("assets", {})
        links = feat.get("links", [])
        browse_url = None

        for link in links:
            if link.get("rel") == "thumbnail":
                browse_url = link.get("href")
                break

        if not browse_url:
            thumb_href = (
                (assets.get("thumbnail") or {}).get("href")
                or (assets.get("reduced_resolution_browse") or {}).get("href")
            )
            s3_key = _stac_href_to_s3_key(thumb_href or "")
            if s3_key:
                browse_url = f"{_API_BASE_URL}/api/v1/imagery/s3/download?s3_key={quote(s3_key, safe='')}"
            else:
                browse_url = thumb_href

        platform = props.get("platform", "landsat")
        spacecraft = platform.upper().replace("-", "_")

        items.append(
            ImageryResult(
                entityId=item_id,
                displayId=item_id,
                acquisitionDate=acq_date,
                cloudCover=cloud_cover,
                browseUrl=browse_url,
                spatialBounds=SpatialBounds(
                    north=float(bbox[3]) if len(bbox) > 3 else 0,
                    south=float(bbox[1]) if len(bbox) > 1 else 0,
                    east=float(bbox[2]) if len(bbox) > 2 else 0,
                    west=float(bbox[0]) if len(bbox) > 0 else 0,
                ),
                sensor=spacecraft,
                dataset="landsat-c2-l2",
                provider="aws",
            )
        )

    next_cursor = _extract_stac_next_cursor(data)
    return SearchResponse(
        results=items,
        totalHits=total_hits,
        nextCursor=next_cursor,
        hasMore=bool(next_cursor),
    )


async def _aws_sentinel_search(req: SearchRequest) -> SearchResponse:
    """Search Sentinel-2 imagery using Element84 Earth Search STAC API."""
    collection = SENTINEL_COLLECTION_L2A
    if (req.collection or "").strip().lower() in {"sentinel-2-c1-l2a", "c1", "collection1"}:
        collection = SENTINEL_COLLECTION_C1_L2A

    search_body: dict = {
        "collections": [collection],
        "bbox": [req.west, req.south, req.east, req.north],
        "datetime": f"{req.startDate}T00:00:00Z/{req.endDate}T23:59:59Z",
        "limit": req.maxResults,
        "sortby": [{"field": "properties.datetime", "direction": "desc"}],
    }

    if req.maxCloudCover < 100:
        search_body["query"] = {"eo:cloud_cover": {"lte": req.maxCloudCover}}

    try:
        async with httpx.AsyncClient() as client:
            if req.pageCursor:
                cursor_data = None
                try:
                    cursor_data = json.loads(req.pageCursor)
                except Exception:
                    pass

                if isinstance(cursor_data, dict) and cursor_data.get("method") == "POST":
                    url = cursor_data["url"]
                    if not _is_allowed_cursor_url(url, STAC_API_URL):
                        return SearchResponse(error="Invalid AWS cursor URL.")
                    resp = await client.post(url, json=cursor_data["body"], timeout=30)
                else:
                    if not _is_allowed_cursor_url(req.pageCursor, STAC_API_URL):
                        return SearchResponse(error="Invalid AWS cursor URL.")
                    resp = await client.get(req.pageCursor, timeout=30)
            else:
                resp = await client.post(
                    f"{STAC_API_URL}/search",
                    json=search_body,
                    timeout=30,
                )
            if resp.status_code != 200:
                print(f"DEBUG: Sentinel STAC search failed HTTP {resp.status_code}: {resp.text[:300]}", flush=True)
                return SearchResponse(error=f"STAC search failed with HTTP {resp.status_code}")
            data = resp.json()
    except httpx.RequestError as e:
        print(f"DEBUG: Sentinel STAC search network error: {e}", flush=True)
        return SearchResponse(error=f"STAC network error: {str(e)}")

    total_hits = data.get("context", {}).get("matched") or data.get("numberMatched") or 0
    features = data.get("features", [])

    items: List[ImageryResult] = []
    for feat in features:
        props = feat.get("properties", {})
        item_id = feat.get("id", "")
        cloud_cover = float(props.get("eo:cloud_cover", 0) or 0)
        acq_date = (props.get("datetime") or "")[:10]
        bbox = feat.get("bbox", [0, 0, 0, 0])
        assets = feat.get("assets", {})
        links = feat.get("links", [])

        browse_url = None
        for link in links:
            if link.get("rel") == "thumbnail":
                browse_url = link.get("href")
                break

        if not browse_url:
            browse_url = (
                (assets.get("thumbnail") or {}).get("href")
                or (assets.get("visual") or {}).get("href")
                or (assets.get("overview") or {}).get("href")
            )

        items.append(
            ImageryResult(
                entityId=item_id,
                displayId=item_id,
                acquisitionDate=acq_date,
                cloudCover=cloud_cover,
                browseUrl=browse_url,
                spatialBounds=SpatialBounds(
                    north=float(bbox[3]) if len(bbox) > 3 else 0,
                    south=float(bbox[1]) if len(bbox) > 1 else 0,
                    east=float(bbox[2]) if len(bbox) > 2 else 0,
                    west=float(bbox[0]) if len(bbox) > 0 else 0,
                ),
                sensor="SENTINEL_2",
                dataset=collection,
                provider="aws",
            )
        )

    next_cursor = _extract_stac_next_cursor(data)
    return SearchResponse(
        results=items,
        totalHits=total_hits,
        nextCursor=next_cursor,
        hasMore=bool(next_cursor),
    )


@router.get("/imagery/aws/bands/{scene_id}")
async def list_aws_landsat_bands(scene_id: str):
    """List COG band files for a Landsat scene via STAC catalog.

    Looks up the STAC item by ID and returns S3 keys for
    Requester Pays download/ingest. Tries both L2 and L1 collections
    so that Landsat 4/5 (L1-only) are handled automatically.
    """
    # Landsat 4 and 5 scene IDs start with LT04 / LT05.
    # On Element84, they are found in landsat-c2-l2.
    # On USGS, they are often in landsat-c2l1.
    modern_collections = [STAC_LANDSAT_COLLECTION_L2, STAC_LANDSAT_COLLECTION_L1]
    legacy_collections = [LEGACY_LANDSAT_COLLECTION_L2, LEGACY_LANDSAT_COLLECTION_L1]
    scene_id_candidates = [scene_id]
    if scene_id.endswith("_SR"):
        scene_id_candidates.append(scene_id[:-3])
    else:
        scene_id_candidates.append(f"{scene_id}_SR")

    item = None
    found_collection = None
    found_source = None
    try:
        async with httpx.AsyncClient() as client:
            search_targets = [
                (STAC_API_URL, modern_collections, "earth-search"),
                (LEGACY_LANDSAT_STAC_API_URL, legacy_collections, "landsatlook"),
            ]
            for base_url, collections, source_name in search_targets:
                if item is not None:
                    break
                for collection in collections:
                    if item is not None:
                        break
                    for candidate_scene_id in scene_id_candidates:
                        item_url = f"{base_url}/collections/{collection}/items/{candidate_scene_id}"
                        print(f"DEBUG: Fetching AWS bands from STAC: {item_url}", flush=True)
                        resp = await client.get(item_url, timeout=15)
                        if resp.status_code == 200:
                            item = resp.json()
                            found_collection = collection
                            found_source = source_name
                            print(
                                f"DEBUG: Successfully found {candidate_scene_id} in {collection} ({source_name})",
                                flush=True,
                            )
                            break
                        print(
                            f"DEBUG: {candidate_scene_id} NOT found in {collection} ({source_name}) (HTTP {resp.status_code})",
                            flush=True,
                        )
        if item is None:
            all_collections = modern_collections + legacy_collections
            raise HTTPException(
                status_code=404,
                detail=(
                    f"Scene {scene_id} not found in STAC collections (tried {all_collections}) "
                    f"with IDs {scene_id_candidates}"
                ),
            )
    except HTTPException:
        raise
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"STAC API error: {str(e)}")

    props = item.get("properties", {})
    assets = item.get("assets", {})

    spacecraft = scene_id[:4]
    col = props.get("landsat:collection_number", "02")
    wrs_path = str(props.get("landsat:wrs_path", "")).zfill(3)
    wrs_row = str(props.get("landsat:wrs_row", "")).zfill(3)

    bands = []
    for asset_key, asset_info in assets.items():
        asset_type = asset_info.get("type", "")
        if "geotiff" not in asset_type:
            continue

        # Prefer alternate.s3 href when available (LandsatLook legacy STAC),
        # then fall back to the regular href.
        s3_href = (
            ((asset_info.get("alternate") or {}).get("s3") or {}).get("href")
            or asset_info.get("href", "")
        )
        s3_key = _stac_href_to_s3_key(s3_href)
        if not s3_key:
            continue

        # Build S3 key for boto3 / proxy download (Requester Pays)
        filename = s3_href.split("/")[-1]
        eo_bands = asset_info.get("eo:bands", [])
        band_label = eo_bands[0].get("common_name", asset_key) if eo_bands else asset_key

        raster_bands = asset_info.get("raster:bands", [])
        resolution = f"{raster_bands[0].get('spatial_resolution', 30)}m" if raster_bands else "30m"

        bands.append({
            "name": band_label.upper(),
            "fullName": filename,
            "resolution": resolution,
            "s3Key": s3_key,
            "size": 0,
        })

    bands.sort(key=lambda b: b["name"])

    return {
        "sceneId": scene_id,
        "productId": scene_id,
        "source": found_source,
        "collection": found_collection,
        "bands": bands,
    }


@router.get("/imagery/aws/sentinel-bands/{scene_id}")
async def list_aws_sentinel_bands(scene_id: str):
    """List Sentinel-2 band files via Earth Search STAC."""
    item = None
    collections_to_try = [SENTINEL_COLLECTION_L2A, SENTINEL_COLLECTION_C1_L2A]

    try:
        async with httpx.AsyncClient() as client:
            for collection in collections_to_try:
                item_url = f"{STAC_API_URL}/collections/{collection}/items/{scene_id}"
                print(f"DEBUG: Fetching Sentinel bands from STAC: {item_url}", flush=True)
                resp = await client.get(item_url, timeout=15)
                if resp.status_code == 200:
                    item = resp.json()
                    print(f"DEBUG: Successfully found Sentinel scene in {collection}", flush=True)
                    break
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"STAC API error: {str(e)}")

    if item is None:
        raise HTTPException(
            status_code=404,
            detail=f"Scene {scene_id} not found in Sentinel STAC collections {collections_to_try}",
        )

    assets = item.get("assets", {})
    bands = []
    for asset_key, asset_info in assets.items():
        asset_type = (asset_info.get("type") or "").lower()
        if "geotiff" not in asset_type and "cog" not in asset_type:
            continue

        s3_href = asset_info.get("href", "")
        s3_key = _stac_href_to_sentinel_s3_key(s3_href)
        if not s3_key:
            continue

        filename = s3_href.split("/")[-1]
        eo_bands = asset_info.get("eo:bands", [])
        band_label = eo_bands[0].get("common_name", asset_key) if eo_bands else asset_key

        raster_bands = asset_info.get("raster:bands", [])
        resolution = f"{raster_bands[0].get('spatial_resolution', 10)}m" if raster_bands else "10m"

        bands.append({
            "name": band_label.upper(),
            "fullName": filename,
            "resolution": resolution,
            "s3Key": s3_key,
            "size": 0,
        })

    bands.sort(key=lambda b: b["name"])
    return {
        "sceneId": scene_id,
        "productId": scene_id,
        "bands": bands,
    }


@router.get("/imagery/s3/download")
async def download_s3_band(s3_key: str, bucket: Optional[str] = None):
    """Proxy download of a Landsat/Sentinel band file from S3.

    Landsat on usgs-landsat requires RequestPayer=requester.
    Sentinel on sentinel-cogs is usually public, but we retry with
    RequestPayer=requester when AWS returns 403.
    """
    import boto3
    from botocore import UNSIGNED
    from botocore.config import Config
    from botocore.exceptions import ClientError

    if not s3_key or ".." in s3_key:
        raise HTTPException(status_code=400, detail="Invalid S3 key")

    target_bucket = (bucket or "").strip()
    if not target_bucket:
        # Keep old behavior as default (Landsat), but auto-detect Sentinel prefixes.
        sentinel_prefixes = ("sentinel-s2-l2a-cogs/", "sentinel-s2-l2a/", "sentinel-s2-c1-l2a/")
        target_bucket = SENTINEL_BUCKET if s3_key.startswith(sentinel_prefixes) else "usgs-landsat"
    use_requester_pays = target_bucket == "usgs-landsat"

    filename = s3_key.split("/")[-1]

    if target_bucket == SENTINEL_BUCKET:
        # Sentinel COGs are public; unsigned requests avoid IAM policy restrictions.
        s3 = boto3.client(
            's3',
            region_name=os.environ.get('AWS_DEFAULT_REGION', 'us-west-2'),
            config=Config(signature_version=UNSIGNED, retries={'max_attempts': 3, 'mode': 'standard'})
        )
    else:
        s3 = boto3.client(
            's3',
            region_name=os.environ.get('AWS_DEFAULT_REGION', 'us-west-2'),
            aws_access_key_id=os.environ.get('AWS_ACCESS_KEY_ID'),
            aws_secret_access_key=os.environ.get('AWS_SECRET_ACCESS_KEY'),
            config=Config(retries={'max_attempts': 3, 'mode': 'standard'})
        )

    get_object_kwargs = {
        "Bucket": target_bucket,
        "Key": s3_key,
    }
    if use_requester_pays:
        get_object_kwargs["RequestPayer"] = "requester"

    try:
        s3_obj = s3.get_object(**get_object_kwargs)
    except ClientError as e:
        code = str(e.response.get("Error", {}).get("Code", ""))
        can_retry_as_requester = (
            target_bucket == SENTINEL_BUCKET
            and not use_requester_pays
            and code in {"403", "AccessDenied", "Forbidden"}
        )
        if can_retry_as_requester:
            retry_kwargs = dict(get_object_kwargs)
            retry_kwargs["RequestPayer"] = "requester"
            try:
                s3_obj = s3.get_object(**retry_kwargs)
            except Exception as retry_err:
                print(f"DEBUG: S3 download proxy retry error: {retry_err}", flush=True)
                raise HTTPException(status_code=502, detail=f"Failed to fetch from S3: {str(retry_err)}")
        else:
            print(f"DEBUG: S3 download proxy error: {e}", flush=True)
            raise HTTPException(status_code=502, detail=f"Failed to fetch from S3: {str(e)}")
    except Exception as e:
        print(f"DEBUG: S3 download proxy error: {e}", flush=True)
        raise HTTPException(status_code=502, detail=f"Failed to fetch from S3: {str(e)}")

    content_length = s3_obj.get("ContentLength", 0)
    content_type = s3_obj.get("ContentType") or "application/octet-stream"

    async def stream_s3():
        body = s3_obj["Body"]
        while True:
            chunk = body.read(8 * 1024 * 1024)  # 8MB chunks
            if not chunk:
                break
            yield chunk
        body.close()

    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
    }
    if content_length:
        headers["Content-Length"] = str(content_length)

    return StreamingResponse(
        stream_s3(),
        media_type=content_type,
        headers=headers,
    )


# ═════════════════════════════════════════════════════════════════════════════
#  Main search endpoint (AWS-only)
# ═════════════════════════════════════════════════════════════════════════════
@router.post("/imagery/search", response_model=SearchResponse)
async def search_imagery(req: SearchRequest):
    requested_sensor = _normalize_sensor(req.satellite or req.sensor, req.dataset)
    if requested_sensor == "sentinel":
        return await _aws_sentinel_search(req)
    return await _aws_landsat_search(req)


# ═════════════════════════════════════════════════════════════════════════════
#  Download endpoint (deprecated in AWS-only flow)
# ═════════════════════════════════════════════════════════════════════════════
@router.post("/imagery/download", response_model=DownloadResponse)
async def get_download_urls(req: DownloadRequest):
    return DownloadResponse(
        downloads=[],
        error="Direct scene download endpoint is disabled. Use S3-based ingest endpoints.",
    )
