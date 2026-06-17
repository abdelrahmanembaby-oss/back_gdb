"""Background GIS tools for acquisition, preprocessing, and map creation."""

import os
import re
import time
import math

import gzip
import shutil
from pathlib import Path
from typing import Optional

import geopandas as gpd
import httpx
import rasterio
import uuid6
from uuid import UUID
from rasterio.enums import ColorInterp
from rasterio.mask import mask
from rasterio.merge import merge
from tenacity import before_sleep_log, retry, retry_if_exception_type, stop_after_attempt, wait_exponential
from app.core.logging import logger
from app.core.config import settings
from app.sdk import runtime as sdk_runtime, AssetID, storage
from app.core.agents.tools.base import internal_tool
from app.core.execution.contracts import ToolResult
from app.services.gis.vector import preprocess_vector_asset
from app.services.gis.raster import preprocess_raster_asset
from app.utils.files import get_current_workspace


def _report_phase(message: str, percent: float | None = None, step_id: Optional[str] = None) -> None:
    if sdk_runtime.context and sdk_runtime.context.is_initialized():
        sdk_runtime.context.report_progress(str(message or "").strip() or "Working...", percent=percent)

_NATURAL_EARTH_COUNTRIES_URL = "https://naturalearth.s3.amazonaws.com/110m_cultural/ne_110m_admin_0_countries.zip"
_COUNTRY_NAME_TO_ISO3: dict[str, str] | None = None
_NATURAL_EARTH_THEMES: dict[str, dict[str, object]] = {
    "admin_0_countries": {
        "category": "cultural",
        "filename": "ne_{scale}_admin_0_countries.zip",
        "scales": {"10m", "50m", "110m"},
    },
    "admin_1_states_provinces": {
        "category": "cultural",
        "filename": "ne_{scale}_admin_1_states_provinces.zip",
        "scales": {"10m", "50m"},
    },
    "populated_places": {
        "category": "cultural",
        "filename": "ne_{scale}_populated_places.zip",
        "scales": {"10m", "50m", "110m"},
    },
    "roads": {
        "category": "cultural",
        "filename": "ne_{scale}_roads.zip",
        "scales": {"10m"},
    },
    "railroads": {
        "category": "cultural",
        "filename": "ne_{scale}_railroads.zip",
        "scales": {"10m"},
    },
    "urban_areas": {
        "category": "cultural",
        "filename": "ne_{scale}_urban_areas.zip",
        "scales": {"10m", "50m"},
    },
    "parks_and_protected_lands": {
        "category": "cultural",
        "filename": "ne_{scale}_parks_and_protected_lands.zip",
        "scales": {"10m"},
    },
    "rivers_lake_centerlines": {
        "category": "physical",
        "filename": "ne_{scale}_rivers_lake_centerlines.zip",
        "scales": {"10m", "50m", "110m"},
    },
    "lakes": {
        "category": "physical",
        "filename": "ne_{scale}_lakes.zip",
        "scales": {"10m", "50m", "110m"},
    },
    "land": {
        "category": "physical",
        "filename": "ne_{scale}_land.zip",
        "scales": {"10m", "50m", "110m"},
    },
    "ocean": {
        "category": "physical",
        "filename": "ne_{scale}_ocean.zip",
        "scales": {"10m", "50m", "110m"},
    },
    "coastline": {
        "category": "physical",
        "filename": "ne_{scale}_coastline.zip",
        "scales": {"10m", "50m", "110m"},
    },
    "geography_marine_polys": {
        "category": "physical",
        "filename": "ne_{scale}_geography_marine_polys.zip",
        "scales": {"10m"},
    },
}
_NATURAL_EARTH_SCALES = {"10m", "50m", "110m"}
_WORLDPOP_YEARS = set(range(2000, 2021))
_PLANETARY_COMPUTER_STAC_URL = "https://planetarycomputer.microsoft.com/api/stac/v1"


@retry(
    stop=stop_after_attempt(4),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    retry=retry_if_exception_type(Exception),
    before_sleep=before_sleep_log(logger, logger.level if hasattr(logger, "level") else 20),
    reraise=True,
)
def _planetary_computer_search_items(
    collection: str,
    *,
    bbox: list[float],
    datetime_range: str,
):
    """Query Planetary Computer STAC with retry/backoff for transient upstream timeouts."""
    from pystac_client import Client
    import planetary_computer

    client = Client.open(
        _PLANETARY_COMPUTER_STAC_URL,
        modifier=planetary_computer.sign_inplace,
    )
    search = client.search(
        collections=[collection],
        bbox=bbox,
        datetime=datetime_range,
    )
    return list(search.items())


def _normalize_country_name(value: str) -> str:
    normalized = " ".join((value or "").strip().lower().replace("-", " ").split())
    return normalized.removeprefix("the ")


def _build_country_name_index() -> dict[str, str]:
    import geopandas as gpd

    gdf = gpd.read_file(_NATURAL_EARTH_COUNTRIES_URL)
    lookup: dict[str, str] = {}
    candidate_columns = [
        "NAME",
        "NAME_LONG",
        "ADMIN",
        "BRK_NAME",
        "FORMAL_EN",
        "SOVEREIGNT",
        "ABBREV",
        "POSTAL",
    ]
    for _, row in gdf.iterrows():
        iso3 = str(row.get("ISO_A3") or "").strip().upper()
        if len(iso3) != 3 or iso3 == "-99":
            continue
        for col in candidate_columns:
            raw = row.get(col)
            if raw is None:
                continue
            name = _normalize_country_name(str(raw))
            if name:
                lookup[name] = iso3
    # Common aliases that Natural Earth does not always cover in the exact form users type.
    lookup.update(
        {
            "usa": "USA",
            "us": "USA",
            "uk": "GBR",
            "u k": "GBR",
            "uae": "ARE",
            "dr congo": "COD",
            "drc": "COD",
            "congo kinshasa": "COD",
            "republic of the congo": "COG",
            "congo brazzaville": "COG",
            "south korea": "KOR",
            "north korea": "PRK",
            "russia": "RUS",
            "laos": "LAO",
            "vietnam": "VNM",
            "venezuela": "VEN",
            "bolivia": "BOL",
            "tanzania": "TZA",
            "syria": "SYR",
            "iran": "IRN",
            "moldova": "MDA",
        }
    )
    return lookup


def _resolve_country_to_iso3(country: str) -> str:
    global _COUNTRY_NAME_TO_ISO3

    candidate = (country or "").strip()
    if len(candidate) == 3 and candidate.isalpha():
        return candidate.upper()

    if _COUNTRY_NAME_TO_ISO3 is None:
        _COUNTRY_NAME_TO_ISO3 = _build_country_name_index()

    normalized = _normalize_country_name(candidate)
    iso3 = _COUNTRY_NAME_TO_ISO3.get(normalized)
    if iso3:
        return iso3
    raise ValueError(f"Could not resolve country '{country}' to an ISO3 code.")


def _resolve_natural_earth_url(theme: str, scale: str) -> str:
    canonical_theme = (theme or "").strip().lower()
    canonical_scale = (scale or "").strip().lower()

    if canonical_scale not in _NATURAL_EARTH_SCALES:
        supported_scales = ", ".join(sorted(_NATURAL_EARTH_SCALES))
        raise ValueError(f"Natural Earth scale must be one of: {supported_scales}.")

    match = _NATURAL_EARTH_THEMES.get(canonical_theme)
    if not match:
        supported_themes = ", ".join(sorted(_NATURAL_EARTH_THEMES))
        raise ValueError(f"Unsupported Natural Earth theme '{theme}'. Supported themes: {supported_themes}.")

    allowed_scales = match["scales"]
    if canonical_scale not in allowed_scales:
        supported = ", ".join(sorted(allowed_scales))
        raise ValueError(f"Natural Earth theme '{theme}' supports scales: {supported}.")

    category = str(match["category"])
    filename_template = str(match["filename"])
    filename = filename_template.format(scale=canonical_scale)
    return f"https://naturalearth.s3.amazonaws.com/{canonical_scale}_{category}/{filename}"


def _resolve_worldpop_url(country: str, year: int) -> tuple[str, str]:
    if year not in _WORLDPOP_YEARS:
        supported_years = f"{min(_WORLDPOP_YEARS)}-{max(_WORLDPOP_YEARS)}"
        raise ValueError(f"WorldPop year must be within {supported_years}.")

    iso3 = _resolve_country_to_iso3(country)
    iso3_lower = iso3.lower()
    url = (
        "https://data.worldpop.org/GIS/Population/Global_2000_2020_1km/"
        f"{year}/{iso3}/{iso3_lower}_ppp_{year}_1km_Aggregated.tif"
    )
    return url, iso3


def _srtm_tile_name(lat: int, lon: int) -> str:
    lat_prefix = "N" if lat >= 0 else "S"
    lon_prefix = "E" if lon >= 0 else "W"
    return f"{lat_prefix}{abs(lat):02d}{lon_prefix}{abs(lon):03d}"


def _iter_srtm_tiles(bounds_wgs84: tuple[float, float, float, float]) -> list[tuple[int, int, str]]:
    minx, miny, maxx, maxy = bounds_wgs84
    lon_values = range(math.floor(minx), math.ceil(maxx))
    lat_values = range(math.floor(miny), math.ceil(maxy))
    tiles: list[tuple[int, int, str]] = []
    for lat in lat_values:
        for lon in lon_values:
            tiles.append((lat, lon, _srtm_tile_name(lat, lon)))
    return tiles


@retry(
    stop=stop_after_attempt(4),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    retry=retry_if_exception_type((httpx.HTTPError, httpx.TransportError)),
    before_sleep=before_sleep_log(logger, logger.level if hasattr(logger, "level") else 20),
    reraise=True,
)
def _httpx_get_with_retry(url: str) -> httpx.Response:
    resp = httpx.get(
        url,
        follow_redirects=True,
        headers={"User-Agent": "griidai"},
        timeout=httpx.Timeout(180.0, connect=45.0),
    )
    resp.raise_for_status()
    return resp


@retry(
    stop=stop_after_attempt(4),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    retry=retry_if_exception_type((httpx.HTTPError, httpx.TransportError)),
    before_sleep=before_sleep_log(logger, logger.level if hasattr(logger, "level") else 20),
    reraise=True,
)
def _httpx_get_with_retry_options(
    url: str,
    *,
    params: dict | None = None,
    headers: dict | None = None,
    timeout: httpx.Timeout | None = None,
) -> httpx.Response:
    resp = httpx.get(
        url,
        params=params,
        follow_redirects=True,
        headers=headers or {"User-Agent": "griidai"},
        timeout=timeout or httpx.Timeout(180.0, connect=45.0),
    )
    resp.raise_for_status()
    return resp


@retry(
    stop=stop_after_attempt(4),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    retry=retry_if_exception_type((httpx.HTTPError, httpx.TransportError)),
    before_sleep=before_sleep_log(logger, logger.level if hasattr(logger, "level") else 20),
    reraise=True,
)
def _download_httpx_stream_to_file(url: str, destination: Path) -> None:
    with httpx.stream(
        "GET",
        url,
        follow_redirects=True,
        headers={"User-Agent": "griidai"},
        timeout=httpx.Timeout(180.0, connect=45.0),
    ) as resp:
        resp.raise_for_status()
        with open(destination, "wb") as fh:
            for chunk in resp.iter_bytes():
                if chunk:
                    fh.write(chunk)


def _find_highest_available_gadm_level(iso3: str, requested_level: int) -> int | None:
    """Return the highest available GADM JSON level at or below the requested level."""
    for candidate_level in range(min(requested_level, 4), -1, -1):
        candidate_url = f"https://geodata.ucdavis.edu/gadm/gadm4.1/json/gadm41_{iso3}_{candidate_level}.json"
        try:
            _httpx_get_with_retry(candidate_url)
            return candidate_level
        except httpx.HTTPStatusError as e:
            if e.response is not None and e.response.status_code == 404:
                continue
            raise
    return None


def _select_best_nominatim_feature(gdf: gpd.GeoDataFrame, place_name: str) -> gpd.GeoDataFrame:
    query = (place_name or "").strip().lower()

    def _score(row) -> tuple[int, float, int]:
        name = str(row.get("name") or "").strip().lower()
        display_name = str(row.get("display_name") or "").strip().lower()
        category = str(row.get("category") or "").strip().lower()
        addresstype = str(row.get("addresstype") or "").strip().lower()
        place_rank = int(row.get("place_rank") or 0)
        importance = float(row.get("importance") or 0.0)

        exact_name = name == query
        starts_display = display_name.startswith(query + ",") or display_name == query
        settlement_like = addresstype in {
            "city",
            "town",
            "village",
            "municipality",
            "suburb",
        }
        broad_admin_like = category == "boundary" or addresstype in {
            "county",
            "state",
            "province",
            "region",
            "district",
            "country",
        }
        score = 0
        if exact_name:
            score += 4
        if starts_display:
            score += 2
        if settlement_like:
            score += 2
        if broad_admin_like:
            score -= 1
        return (score, importance, place_rank)

    ranked = gdf.copy()
    ranked["_match_score"] = ranked.apply(_score, axis=1)
    ranked = ranked.sort_values("_match_score", ascending=False).reset_index(drop=True)
    return ranked.head(1).drop(columns=["_match_score"])




@internal_tool(
    is_background=True,
    display_name="Place Boundary",
    failure_hint="Use `web_search` to find an alternative boundary source and acquire via `download_file` (direct URLs) or `run_python` (APIs, auth, pagination).",
)
def nominatim_place_boundary(
    place_name: str,
    save_name: str,
):
    """Resolve one named place boundary and save it as a workspace vector asset.

    Use for a single named place or administrative boundary.
    Do not use when you need a full administrative layer with many features;
    use `gadm_boundary_dataset` instead.
    Prefer natural place names such as ``Riyadh, Saudi Arabia`` or
    ``Tamil Nadu, India``. Avoid qualifiers like ``(city)``.

    Args:
            place_name: Human-readable place or administrative unit name.
            save_name: Output asset name. A `.parquet` extension will be added if missing.

    Returns:
            ToolResult: A vector asset containing the resolved boundary geometry.
    """
    try:
        session_id = sdk_runtime.get_session_id()
        _report_phase("Finding the boundary...", 5)

        resp = _httpx_get_with_retry_options(
            "https://nominatim.openstreetmap.org/search",
            params={"q": place_name, "format": "geojson", "polygon_geojson": 1, "limit": 10},
            headers={"User-Agent": "griidai"},
            timeout=httpx.Timeout(60.0, connect=10.0),
        )
        data = resp.json()

        if not data.get("features"):
            return ToolResult(message=f"No place boundary found for '{place_name}'", status="FAILURE", payload={})

        _report_phase("Preparing the boundary...", 20)

        gdf = gpd.GeoDataFrame.from_features(data["features"], crs="EPSG:4326")
        gdf = gdf[gdf.geometry.notna()].copy()
        gdf["geometry"] = gdf.geometry.make_valid()
        gdf = gdf[gdf.geometry.is_valid & ~gdf.geometry.is_empty].copy()
        gdf = gdf[gdf.geometry.geom_type.isin(["Polygon", "MultiPolygon"])].reset_index(drop=True)

        if gdf.empty:
            return ToolResult(
                message=f"No valid polygon boundary returned for '{place_name}'",
                status="FAILURE",
                payload={},
            )

        gdf = _select_best_nominatim_feature(gdf, place_name)

        out_name = save_name if save_name.endswith(".parquet") else os.path.splitext(save_name)[0] + ".parquet"

        session_dir = get_current_workspace(session_id)
        tmp_dir = session_dir / "_tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / f"boundary_{uuid6.uuid7()}.parquet"
        gdf.to_parquet(tmp_path)

        _report_phase("Saving the boundary...", 40)

        asset_id = str(uuid6.uuid7())
        vector_result = preprocess_vector_asset(
            file_path=Path(tmp_path),
            optimized_dir=session_dir,
            root_asset_id=asset_id,
            asset_name=Path(out_name).stem,
            pmtiles_dir=session_dir,
            report_progress=sdk_runtime.context.report_progress if sdk_runtime.context else None,
        )

        return ToolResult(
            message=f"Resolved boundary for '{place_name}'",
            payload={"output": Path(out_name).stem},
            artifacts=vector_result.artifacts,
        )
    except Exception as e:
        logger.error(f"Nominatim boundary error: {e}", exc_info=True)
        return ToolResult(message=f"Boundary lookup failed: {e}", status="FAILURE", payload={})


@internal_tool(
    is_background=True,
    display_name="Admin Boundaries",
    failure_hint="Try `nominatim_place_boundary` for a single named-place boundary, or use `web_search` to find an alternative source and acquire via `download_file` (direct URLs) or `run_python` (APIs, auth, pagination).",
)
def gadm_boundary_dataset(
    country: str,
    level: int,
    save_name: str,
):
    """Download a GADM admin boundary layer and save it as a workspace vector asset.

    Use when the country and GADM level are known and you need a full admin layer.
    Do not use for one named place boundary; use `nominatim_place_boundary` instead.

    Args:
            country: Country name or ISO3 code.
            level: Administrative level from 0 to 4.
            save_name: Output asset name. A `.parquet` extension will be added if missing.

    Returns:
            ToolResult: A standardized vector asset containing the requested GADM boundaries.
    """
    import os
    from pathlib import Path

    import geopandas as gpd
    import httpx

    from app.services.gis.vector import preprocess_vector_asset
    from app.utils.files import get_current_workspace

    try:
        session_id = sdk_runtime.get_session_id()
        if level not in {0, 1, 2, 3, 4}:
            return ToolResult(message="GADM level must be an integer from 0 to 4.", status="FAILURE", payload={})

        _report_phase("Finding the requested area...", 5)

        iso3 = _resolve_country_to_iso3(country)
        url = f"https://geodata.ucdavis.edu/gadm/gadm4.1/json/gadm41_{iso3}_{level}.json"

        _report_phase("Loading boundary data...", 15)

        resp = _httpx_get_with_retry(url)

        _report_phase("Preparing boundary data...", 35)

        gdf = gpd.GeoDataFrame.from_features(resp.json().get("features", []), crs="EPSG:4326")
        gdf = gdf[gdf.geometry.notna()].copy()
        if gdf.empty:
            return ToolResult(
                message=f"GADM returned no boundary features for country='{country}' level={level}.",
                status="FAILURE",
                payload={},
            )

        gdf["geometry"] = gdf.geometry.make_valid()
        gdf = gdf[gdf.geometry.is_valid & ~gdf.geometry.is_empty].copy()
        gdf = gdf.reset_index(drop=True)
        if gdf.empty:
            return ToolResult(
                message=f"GADM boundary data for country='{country}' level={level} contains no valid geometries.",
                status="FAILURE",
                payload={},
            )

        out_name = save_name if save_name.endswith(".parquet") else os.path.splitext(save_name)[0] + ".parquet"
        session_dir = get_current_workspace(session_id)
        tmp_dir = session_dir / "_tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / f"gadm_{iso3.lower()}_{level}_{uuid6.uuid7()}.parquet"
        gdf.to_parquet(tmp_path)

        _report_phase("Saving the boundary...", 55)

        asset_id = str(uuid6.uuid7())
        vector_result = preprocess_vector_asset(
            file_path=Path(tmp_path),
            optimized_dir=session_dir,
            root_asset_id=asset_id,
            asset_name=Path(out_name).stem,
            pmtiles_dir=session_dir,
            report_progress=sdk_runtime.context.report_progress if sdk_runtime.context else None,
        )

        return ToolResult(
            message=f"Downloaded GADM level {level} boundaries for {country}",
            payload={"output": Path(out_name).stem, "iso3": iso3, "level": level},
            artifacts=vector_result.artifacts,
        )
    except ValueError as e:
        return ToolResult(message=str(e), status="FAILURE", payload={})
    except httpx.HTTPStatusError as e:
        if e.response is not None and e.response.status_code == 404:
            highest_level = _find_highest_available_gadm_level(iso3, level)
            suffix = f" Highest available level is {highest_level}." if highest_level is not None else ""
            return ToolResult(
                message=f"GADM level {level} is not available for {iso3} in GADM 4.1.{suffix}",
                status="FAILURE",
                payload={"iso3": iso3, "level": level, "highest_available_level": highest_level},
            )
        logger.error(f"GADM boundary download failed: {e}", exc_info=True)
        return ToolResult(message=f"GADM boundary download failed: {e}", status="FAILURE", payload={})
    except Exception as e:
        logger.error(f"GADM boundary download failed: {e}", exc_info=True)
        return ToolResult(message=f"GADM boundary download failed: {e}", status="FAILURE", payload={})



# Release is resolved once per process via the overturemaps STAC catalog.
_OVERTURE_RELEASE_CACHE: str | None = None


def _get_overture_release() -> str:
    global _OVERTURE_RELEASE_CACHE
    if _OVERTURE_RELEASE_CACHE is None:
        try:
            from overturemaps.releases import get_latest_release
            _OVERTURE_RELEASE_CACHE = get_latest_release()
            logger.info(f"Overture: resolved latest release → {_OVERTURE_RELEASE_CACHE}")
        except Exception as e:
            _OVERTURE_RELEASE_CACHE = "2026-03-18.0"
            logger.warning(f"Overture: could not resolve latest release ({e}), falling back to {_OVERTURE_RELEASE_CACHE}")
    return _OVERTURE_RELEASE_CACHE


# theme param → overture type name, human description, subtype SQL column (dot-notation for nested structs)
_OVERTURE_TYPES: dict[str, dict] = {
    "buildings": {
        "type": "building",
        "description": "building footprints",
        "subtype_col": "class",
        # class values: residential, commercial, industrial, religious, education, hospital, service, agricultural
    },
    "places": {
        "type": "place",
        "description": "points of interest and named places",
        "subtype_col": "categories.primary",
        # categories.primary values: eat_and_drink, health_and_medical_services, accommodation,
        # financial_service, retail, education, religious_organization, entertainment_and_recreation,
        # public_service_and_government, transportation, active_life, beauty_and_spa, automotive, etc.
        # For places, subtype_contains also searches categories.alternate and names.primary — so
        # natural language terms like "fire_station" or "hospital" work even if the category code differs.
    },
    "roads": {
        "type": "segment",
        "description": "road and path segments",
        "subtype_col": "class",
        # class values: motorway, primary, secondary, tertiary, residential, path, cycleway, footway, track
    },
    "land_use": {
        "type": "land_use",
        "description": "land use polygons",
        "subtype_col": "class",
        # class values: residential, commercial, industrial, forest, farmland, grass, recreation_ground, cemetery
    },
    "water": {
        "type": "water",
        "description": "water bodies and waterways",
        "subtype_col": "subtype",
        # subtype values: river, lake, reservoir, canal, ocean, pond, wetland, stream
    },
    "divisions": {
        "type": "division_area",
        "description": "administrative division areas (filled polygons)",
        "subtype_col": "subtype",
        # subtype values: country, region, county, locality, neighborhood, microhood
    },
    "addresses": {
        "type": "address",
        "description": "postal addresses",
        "subtype_col": None,
        # use name_contains to search street names
    },
    "land": {
        "type": "land",
        "description": "land polygons and coastlines",
        "subtype_col": "subtype",
        # subtype values: land, island, peninsula, isthmus, atoll
    },
    "land_cover": {
        "type": "land_cover",
        "description": "land cover areas (vegetation, urban, snow)",
        "subtype_col": "subtype",
        # subtype values: urban_area, grass, crop, scrub, tree, snow, barren, wetland
    },
    "division_boundary": {
        "type": "division_boundary",
        "description": "administrative boundary lines",
        "subtype_col": "subtype",
        # subtype values: country, region, county, locality
    },
    "building_parts": {
        "type": "building_part",
        "description": "structural parts of buildings (floors, wings, sections)",
        "subtype_col": "class",
    },
    "connectors": {
        "type": "connector",
        "description": "road network junction points connecting road segments",
        "subtype_col": None,
    },
    "infrastructure": {
        "type": "infrastructure",
        "description": "infrastructure features: bridges, pylons, towers, piers",
        "subtype_col": "subtype",
        # subtype values: bridge, pylon, tower, pier, cable, dam, runway
    },
    "bathymetry": {
        "type": "bathymetry",
        "description": "underwater terrain and ocean floor depth contours",
        "subtype_col": "subtype",
    },
}



def _overture_s3_files(type_name: str, release: str, bbox: Optional[list[float]] = None) -> list[str]:
    """Return S3 URLs for Overture parquet files intersecting the bbox.

    Uses the Overture STAC index (stac.overturemaps.org/{release}/collections.parquet)
    to resolve only the specific files that overlap the requested bbox — typically 1-5
    files instead of the full 100-500 file theme listing. Falls back to a full recursive
    S3 listing if the STAC index is unavailable or returns nothing.
    """
    from overturemaps.core import _dataset_path, _get_files_from_stac, _coerce_bbox, type_theme_map
    import pyarrow.fs as pafs

    if bbox:
        try:
            theme = type_theme_map[type_name]
            bbox_obj = _coerce_bbox(bbox)
            stac_paths = _get_files_from_stac(theme, type_name, bbox_obj, release)
            if stac_paths:
                files = [f"s3://{p}" for p in stac_paths]
                logger.info(f"Overture: STAC index resolved {len(files)} file(s) for {type_name} (bbox={bbox})")
                return files
            logger.warning(f"Overture: STAC index returned no files for {type_name}, falling back to full S3 listing.")
        except Exception as e:
            logger.warning(f"Overture: STAC index lookup failed ({e}), falling back to full S3 listing.")

    base_path = _dataset_path(type_name, release)
    s3 = pafs.S3FileSystem(anonymous=True, region="us-west-2")
    file_info = s3.get_file_info(pafs.FileSelector(base_path, recursive=True))
    all_files = [f"s3://{f.path}" for f in file_info if f.path.endswith(".parquet")]
    logger.info(f"Overture: Full S3 listing returned {len(all_files)} files for {type_name}.")
    return all_files


def _sanitize_filter_term(term: str) -> str:
    """Strip characters that cannot appear in safe ILIKE patterns."""
    return re.sub(r"[^\w\s\-]", "", term)[:200]


def _build_overture_query(
    s3_files: list[str],
    min_lon: float, min_lat: float, max_lon: float, max_lat: float,
    theme_cfg: dict,
    subtype_contains: str | None,
    name_contains: str | None,
    max_features: int,
) -> tuple[str, list]:
    """Build a parameterized DuckDB SQL query against explicit Overture S3 parquet URLs.

    Bbox conditions use Overture's per-feature bbox struct for predicate pushdown.
    Subtype and name filters are OR'd for maximum recall.
    For places, subtype_contains also searches categories.alternate and names.primary
    so natural-language terms (e.g. 'fire_station') resolve correctly even when the
    primary category code differs (e.g. 'public_service_and_government').
    """
    # Build the file list literal for read_parquet([...])
    files_literal = "[" + ", ".join(f"'{f}'" for f in s3_files) + "]"

    # Overture per-feature bbox struct columns enable Parquet row-group skipping
    conditions = [
        f"bbox.xmin <= {max_lon}",
        f"bbox.xmax >= {min_lon}",
        f"bbox.ymin <= {max_lat}",
        f"bbox.ymax >= {min_lat}",
    ]
    params: list = []
    subtype_parts: list[str] = []
    name_parts: list[str] = []

    if subtype_contains:
        # Accept comma-separated values: "hospital,clinic" → match any of the terms.
        raw_terms = [_sanitize_filter_term(t.strip()) for t in subtype_contains.split(",") if t.strip()]
        subtype_col = theme_cfg.get("subtype_col")
        for term in raw_terms:
            if subtype_col:
                subtype_parts.append(f"{subtype_col} ILIKE ?")
                params.append(f"%{term}%")
            if theme_cfg["type"] == "place":
                # OR across category columns for the same concept — necessary because
                # a single real-world type (e.g. fire_station) can appear under different
                # category codes or only in the alternate list.
                subtype_parts.append("array_to_string(categories.alternate, ' ') ILIKE ?")
                params.append(f"%{term}%")
                subtype_parts.append("names.primary ILIKE ?")
                params.append(f"%{term.replace('_', ' ')}%")

    if name_contains:
        nc = _sanitize_filter_term(name_contains)
        if theme_cfg["type"] == "address":
            name_parts.append("street ILIKE ?")
        else:
            name_parts.append("names.primary ILIKE ?")
        params.append(f"%{nc}%")

    # Each filter group is AND'd — subtype_contains and name_contains must both match.
    # Within subtype_contains the OR across category columns is intentional (same concept,
    # different column representations).
    if subtype_parts:
        conditions.append(f"({' OR '.join(subtype_parts)})")
    if name_parts:
        conditions.append(f"({' OR '.join(name_parts)})")

    where_clause = " AND ".join(conditions)
    # Fetch max_features + 1 so we can detect truncation without a separate COUNT query
    sql = f"SELECT * FROM read_parquet({files_literal}) WHERE {where_clause} LIMIT {max_features + 1}"
    return sql, params


@internal_tool(
    is_background=True,
    display_name="Overture Maps Data",
    failure_hint="Use `web_search` to find an alternative open data source and acquire via `download_file` (direct URLs) or `run_python` (APIs, auth, pagination).",
)
def overture_dataset(
    theme: str,
    save_name: str,
    place_name: Optional[str] = None,
    bbox: Optional[list[float]] = None,
    subtype_contains: Optional[str] = None,
    name_contains: Optional[str] = None,
    geometry_type: Optional[str] = None,
    max_features: int = 50000,
):
    """Download Overture Maps features as a workspace vector asset.

    Use for OSM-based features: buildings, roads, POIs, land use, water, divisions, addresses,
    land, land cover, or division boundaries. Do not use for a single named boundary — use
    ``nominatim_place_boundary`` instead.

    Args:
        theme: One of: buildings, building_parts, places, roads, connectors, land_use,
            water, divisions, addresses, land, land_cover, division_boundary,
            infrastructure, bathymetry.
        save_name: Output asset name.
        place_name: Human-readable place name (e.g. "Kasaragod"). Features are clipped to
            the resolved boundary polygon, not just the bbox.
        bbox: Explicit bounding box [min_lon, min_lat, max_lon, max_lat]. Overrides place_name.
        subtype_contains: Case-insensitive substring filter on category or class. Accepts
            comma-separated values (e.g. "hospital,clinic" matches either).
        name_contains: Case-insensitive substring filter on feature name. Preferred over
            subtype_contains for POI queries.
        geometry_type: Filter by geometry: "point", "line", or "polygon". Default: all.
        max_features: Maximum features to return (default 50000). Truncation flagged in
            payload as ``truncated: true``.
    """
    import shapely

    theme = (theme or "").strip().lower()
    theme_cfg = _OVERTURE_TYPES.get(theme)
    if not theme_cfg:
        valid = ", ".join(_OVERTURE_TYPES.keys())
        return ToolResult(message=f"Unknown theme '{theme}'. Valid themes: {valid}", status="FAILURE")

    if not place_name and not bbox:
        return ToolResult(message="Either place_name or bbox must be provided.", status="FAILURE")

    try:
        session_id = sdk_runtime.get_session_id()
        # 1. Resolve bbox and place polygon
        place_polygon = None
        if bbox:
            min_lon, min_lat, max_lon, max_lat = bbox
        else:
            _report_phase(f"Resolving boundary for {place_name}...", 5)
            import osmnx as ox
            place_gdf = ox.geocode_to_gdf(place_name)
            if place_gdf is None or place_gdf.empty:
                return ToolResult(message=f"Could not resolve place: '{place_name}'", status="FAILURE")
            place_gdf = place_gdf.to_crs("EPSG:4326")
            min_lon, min_lat, max_lon, max_lat = place_gdf.total_bounds
            place_polygon = place_gdf.geometry.unary_union

        # 2. Query Overture S3 via DuckDB — server-side bbox + subtype + name filtering.
        #    Only matching rows are transferred; no full-theme download required.
        _report_phase(f"Loading {theme_cfg['description']}...", 15)

        release = _get_overture_release()
        s3_files = _overture_s3_files(theme_cfg["type"], release, bbox=[min_lon, min_lat, max_lon, max_lat])
        if not s3_files:
            return ToolResult(
                message=f"No data files found for theme '{theme}' in Overture release {release}.",
                status="FAILURE",
            )
        sql, params = _build_overture_query(
            s3_files, min_lon, min_lat, max_lon, max_lat,
            theme_cfg, subtype_contains, name_contains, max_features,
        )

        # Reuse the task-scoped DuckDB connection (already has cache_httpfs loaded).
        # Add an anonymous S3 secret for the public Overture bucket.
        from app.sdk import duckdb as sdk_duckdb
        con = sdk_duckdb.get_connection()
        con.execute(
            "CREATE SECRET IF NOT EXISTS overture_anon "
            "(TYPE s3, key_id '', secret '', region 'us-west-2');"
        )
        table = con.execute(sql, params).arrow().read_all()

        if table.num_rows == 0:
            return ToolResult(
                message=f"No {theme_cfg['description']} matched the filters for the requested area.",
                status="FAILURE",
            )

        # 3. Detect truncation (we fetched max_features + 1 to avoid a separate COUNT)
        truncated = table.num_rows > max_features
        if truncated:
            table = table.slice(0, max_features)

        # 5. Convert to GeoDataFrame (geometry column is geoarrow.wkb binary)
        _report_phase("Preparing features...", 50)

        geom_wkb = table.column("geometry").to_pylist()
        geometries = shapely.from_wkb(geom_wkb, on_invalid="ignore")

        df = table.drop(["geometry"]).to_pandas()
        gdf = gpd.GeoDataFrame(df, geometry=geometries, crs="EPSG:4326")
        gdf = gdf[gdf.geometry.notna()].copy()
        gdf["geometry"] = gdf.geometry.make_valid()
        gdf = gdf[gdf.geometry.is_valid & ~gdf.geometry.is_empty].reset_index(drop=True)

        # 6. Clip to actual place polygon (not just bbox) when place_name was used
        if place_polygon is not None and not gdf.empty:
            _report_phase("Clipping to boundary...", 60)
            gdf = gdf[gdf.geometry.intersects(place_polygon)].reset_index(drop=True)

        # 7. Filter by geometry type
        if geometry_type and geometry_type.lower() != "all":
            geom_map = {
                "point": ["Point", "MultiPoint"],
                "line": ["LineString", "MultiLineString"],
                "polygon": ["Polygon", "MultiPolygon"],
            }
            allowed_types = geom_map.get(geometry_type.lower())
            if allowed_types:
                gdf = gdf[gdf.geometry.geom_type.isin(allowed_types)].reset_index(drop=True)

        if gdf.empty:
            return ToolResult(
                message="No features matched the filters for the requested area.",
                status="FAILURE",
            )

        # 8. Save and preprocess
        _report_phase("Saving features...", 70)

        session_dir = get_current_workspace(session_id)
        tmp_dir = session_dir / "_tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / f"overture_{theme}_{uuid6.uuid7()}.parquet"
        gdf.to_parquet(tmp_path)

        asset_id = str(uuid6.uuid7())
        out_stem = Path(save_name).stem if save_name else f"{theme}_overture"
        vector_result = preprocess_vector_asset(
            file_path=tmp_path,
            optimized_dir=session_dir,
            root_asset_id=asset_id,
            asset_name=out_stem,
            pmtiles_dir=session_dir,
            report_progress=sdk_runtime.context.report_progress if sdk_runtime.context else None,
        )

        truncation_note = " (result truncated — increase max_features or narrow the area/filters)" if truncated else ""
        return ToolResult(
            message=f"Downloaded {len(gdf):,} {theme_cfg['description']} features{truncation_note}",
            payload={"output": out_stem, "feature_count": len(gdf), "theme": theme, "release": release, "truncated": truncated},
            artifacts=vector_result.artifacts,
        )

    except Exception as e:
        logger.error(f"Overture dataset error: {e}", exc_info=True)
        return ToolResult(message=f"Overture download failed: {e}", status="FAILURE")


@internal_tool(
    is_background=True,
    display_name="Natural Earth Data",
    failure_hint="Use `web_search` to find the Natural Earth dataset directly and acquire via `download_file` (direct URLs) or `run_python` (if extraction or processing is needed).",
)
def natural_earth_dataset(
    theme: str,
    scale: str,
    save_name: str,
):
    """Download a Natural Earth reference layer and save it as a workspace vector asset.

    Use for generic global reference layers when the theme and scale are known.
    Do not use for official country-specific admin boundaries.

    Args:
            theme: Natural Earth layer identifier such as `admin_0_countries`,
            `coastline`, `land`, `lakes`, `rivers_lake_centerlines`, or
            `populated_places`.
        scale: Natural Earth scale: `10m`, `50m`, or `110m`.
        save_name: Output asset name.

    Returns:
        ToolResult: A standardized vector asset for the requested Natural Earth layer.
    """
    try:
        url = _resolve_natural_earth_url(theme, scale)
        effective_name = save_name or f"natural_earth_{theme}_{scale}"
        return download_file(
            url=url,
            save_name=effective_name,
            ingestion_type="shapefile",
        )
    except ValueError as e:
        return ToolResult(message=str(e), status="FAILURE", payload={})
    except Exception as e:
        logger.error(f"Natural Earth download failed: {e}", exc_info=True)
        return ToolResult(message=f"Natural Earth download failed: {e}", status="FAILURE", payload={})


@internal_tool(
    is_background=True,
    display_name="WorldPop Population",
    failure_hint="Use `web_search` to find the WorldPop dataset for the requested country and year, then acquire via `download_file` (direct URLs) or `run_python` (APIs, auth).",
)
def worldpop_dataset(
    country: str,
    year: int,
    save_name: str,
    boundary_asset_id: AssetID | None = None,
):
    """Download a WorldPop population raster and save it as a workspace raster asset.

    Use when the country and year are known.
    If ``boundary_asset_id`` is provided, clip the raster to that AOI first.
    Do not use for arbitrary population sources; use `web_search` plus `run_python`
    if the product or provider is different.

    Args:
            country: Country name or ISO3 code.
            year: WorldPop year from 2000 to 2020.
            save_name: Output asset name.
            boundary_asset_id: Optional boundary asset to clip the country raster to.

    Returns:
        ToolResult: A standardized raster asset for the requested WorldPop layer.
    """
    try:
        session_id = sdk_runtime.get_session_id()
        url, iso3 = _resolve_worldpop_url(country, year)
        effective_name = save_name or f"worldpop_{iso3.lower()}_{year}_1km"
        if not boundary_asset_id:
            return download_file(
                url=url,
                save_name=effective_name,
                ingestion_type="geotiff",
            )

        from app.core.agents.tools.asset_access import resolve_asset_local_file

        _report_phase("Loading the selected area...", 5)

        boundary_path = resolve_asset_local_file(
            boundary_asset_id,
            session_id,
            preferred_file_format="geoparquet",
        )
        boundary = gpd.read_parquet(boundary_path)
        if boundary.empty:
            return ToolResult(message="Boundary asset is empty.", status="FAILURE", payload={})
        if boundary.crs is None:
            return ToolResult(message="Boundary asset has no CRS.", status="FAILURE", payload={})

        boundary_4326 = boundary.to_crs("EPSG:4326")
        geom = [boundary_4326.union_all().__geo_interface__]
        session_dir = get_current_workspace(session_id)
        tmp_dir = session_dir / "_tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        work_dir = tmp_dir / f"worldpop_{uuid6.uuid7()}"
        work_dir.mkdir(parents=True, exist_ok=True)

        try:
            tmp_raster = work_dir / f"{iso3.lower()}_{year}_1km.tif"
            _report_phase("Loading population data...", 15)
            _download_httpx_stream_to_file(url, tmp_raster)

            _report_phase("Focusing on the selected area...", 45)
            clipped_raster = work_dir / f"{iso3.lower()}_{year}_1km_clip.tif"
            with rasterio.open(tmp_raster) as src:
                clipped_data, clipped_transform = mask(src, geom, crop=True, filled=True)
                profile = src.profile.copy()
                profile.update(
                    driver="GTiff",
                    height=clipped_data.shape[1],
                    width=clipped_data.shape[2],
                    transform=clipped_transform,
                    count=clipped_data.shape[0],
                    crs=src.crs,
                )
                with rasterio.open(clipped_raster, "w", **profile) as dst:
                    dst.write(clipped_data)

            _report_phase("Saving the results...", 75)
            asset_id = str(uuid6.uuid7())
            raster_result = preprocess_raster_asset(
                file_path=clipped_raster,
                optimized_dir=session_dir,
                root_asset_id=asset_id,
                asset_name=Path(effective_name).stem,
                report_progress=sdk_runtime.context.report_progress if sdk_runtime.context else None,
            )
            return ToolResult(
                message=f"Downloaded WorldPop population raster for {country} ({year})",
                payload={
                    "output": Path(effective_name).stem,
                    "country_iso3": iso3,
                    "year": year,
                    "clipped_to_boundary": True,
                },
                artifacts=raster_result.artifacts,
            )
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
    except ValueError as e:
        return ToolResult(message=str(e), status="FAILURE", payload={})
    except Exception as e:
        logger.error(f"WorldPop download failed: {e}", exc_info=True)
        return ToolResult(message=f"WorldPop download failed: {e}", status="FAILURE", payload={})


@internal_tool(
    is_background=True,
    display_name="SRTM Elevation",
    failure_hint="Fall back to `run_python` using Planetary Computer or alternative open DEM sources, or use `web_search` to find a direct download URL and acquire via `download_file`.",
)
def srtm_dem_dataset(
    boundary_asset_id: AssetID,
    save_name: str,
    dst_crs: str | None = None,
):
    """Download SRTM DEM tiles for an AOI boundary and save them as a workspace raster asset.

    Use when a DEM is needed and the boundary is already known.
    Do not use for non-SRTM elevation sources; use `web_search` plus `run_python`
    if the source or provider is different.

    Args:
            boundary_asset_id: Asset ID of the boundary geometry to use as the AOI.
            save_name: Output asset name.
            dst_crs: Optional output CRS such as ``EPSG:32637``. If omitted, keep the
                current default output behavior.

    Returns:
        ToolResult: A standardized raster asset for the requested SRTM DEM.
    """
    try:
        session_id = sdk_runtime.get_session_id()
        _report_phase("Loading the selected area...", 5)

        from app.core.agents.tools.asset_access import resolve_asset_local_file
        from osgeo import gdal
        from app.services.gis.vector.crs import normalize_crs

        normalized_dst_crs = normalize_crs(dst_crs) if dst_crs else None
        if dst_crs and not normalized_dst_crs:
            return ToolResult(message=f"Invalid destination CRS: {dst_crs}", status="FAILURE", payload={})

        boundary_path = resolve_asset_local_file(
            boundary_asset_id,
            session_id,
            preferred_file_format="geoparquet",
        )
        boundary = gpd.read_parquet(boundary_path)
        if boundary.empty:
            return ToolResult(message="Boundary asset is empty.", status="FAILURE", payload={})
        if boundary.crs is None:
            return ToolResult(message="Boundary asset has no CRS.", status="FAILURE", payload={})

        boundary_4326 = boundary.to_crs("EPSG:4326")
        bounds = tuple(boundary_4326.total_bounds.tolist())
        minx, miny, maxx, maxy = bounds
        tiles = _iter_srtm_tiles(bounds)
        if not tiles:
            return ToolResult(message="Boundary extent does not intersect any SRTM tiles.", status="FAILURE", payload={})

        session_dir = get_current_workspace(session_id)
        tmp_dir = session_dir / "_tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        work_dir = tmp_dir / f"srtm_{uuid6.uuid7()}"
        work_dir.mkdir(parents=True, exist_ok=True)

        hgt_paths: list[Path] = []
        tile_total = len(tiles)

        try:
            import threading
            from concurrent.futures import ThreadPoolExecutor, as_completed

            completed_count = 0
            progress_lock = threading.Lock()

            def _process_tile(lat: int, _lon: int, tile_name: str) -> Path | None:
                nonlocal completed_count
                gz_url = (
                    "https://elevation-tiles-prod.s3.amazonaws.com/skadi/"
                    f"{'N' if lat >= 0 else 'S'}{abs(lat):02d}/{tile_name}.hgt.gz"
                )
                gz_path = work_dir / f"{tile_name}.hgt.gz"
                hgt_path = work_dir / f"{tile_name}.hgt"

                _download_httpx_stream_to_file(gz_url, gz_path)

                with gzip.open(gz_path, "rb") as src_gz, open(hgt_path, "wb") as dst_hgt:
                    shutil.copyfileobj(src_gz, dst_hgt)

                with progress_lock:
                    completed_count += 1
                    _report_phase("Loading elevation tiles...", 25 + int((completed_count / tile_total) * 33))

                return hgt_path

            _report_phase("Loading elevation tiles...", 25)
            with ThreadPoolExecutor(max_workers=20) as executor:
                futures = {executor.submit(_process_tile, lat, lon, name): name for lat, lon, name in tiles}
                for future in as_completed(futures):
                    result = future.result()
                    if result is not None:
                        hgt_paths.append(result)

            if not hgt_paths:
                return ToolResult(
                    message="No SRTM data overlapped the requested boundary.",
                    status="FAILURE",
                    payload={},
                )

            _report_phase("Combining the loaded data...", 60)
            tmp_raster = work_dir / f"srtm_{uuid6.uuid7()}.tif"
            cutline_path = work_dir / "srtm_cutline.geojson"
            boundary_4326.to_file(cutline_path, driver="GeoJSON")

            gdal.UseExceptions()
            warp_options = gdal.WarpOptions(
                format="GTiff",
                outputBounds=[minx, miny, maxx, maxy],
                dstSRS=normalized_dst_crs or "EPSG:4326",
                cropToCutline=True,
                cutlineDSName=str(cutline_path),
                cutlineLayer=cutline_path.stem,
                multithread=True,
                creationOptions=[
                    "TILED=YES",
                    "COMPRESS=DEFLATE",
                    "BIGTIFF=IF_SAFER",
                ],
                warpOptions=["NUM_THREADS=ALL_CPUS"],
            )
            out_ds = gdal.Warp(str(tmp_raster), [str(path) for path in hgt_paths], options=warp_options)
            if out_ds is None:
                raise RuntimeError(f"GDAL Warp failed: {gdal.GetLastErrorMsg()}")
            out_ds.FlushCache()
            out_ds = None

            with rasterio.open(tmp_raster) as src:
                if src.width == 0 or src.height == 0:
                    return ToolResult(
                        message="No SRTM data overlapped the requested boundary.",
                        status="FAILURE",
                        payload={},
                    )

            _report_phase("Saving the elevation data...", 75)

            asset_id = str(uuid6.uuid7())
            effective_name = save_name or "srtm_dem"
            raster_result = preprocess_raster_asset(
                file_path=tmp_raster,
                optimized_dir=session_dir,
                root_asset_id=asset_id,
                asset_name=Path(effective_name).stem,
                report_progress=sdk_runtime.context.report_progress if sdk_runtime.context else None,
            )

            return ToolResult(
                message=f"Downloaded SRTM DEM for boundary {boundary_asset_id}",
                payload={
                    "output": Path(effective_name).stem,
                    "tiles_used": len(hgt_paths),
                    "bounds_wgs84": list(bounds),
                    "dst_crs": normalized_dst_crs,
                },
                artifacts=raster_result.artifacts,
            )
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
    except Exception as e:
        logger.error(f"SRTM DEM download failed: {e}", exc_info=True)
        return ToolResult(message=f"SRTM DEM download failed: {e}", status="FAILURE", payload={})


@internal_tool(
    is_background=True,
    display_name="ESA WorldCover",
    failure_hint="Fall back to `run_python` using Planetary Computer or alternative land cover sources.",
)
def esa_worldcover_dataset(
    boundary_asset_id: AssetID,
    save_name: str,
    year: int = 2021,
):
    """Download ESA WorldCover for an AOI boundary and save it as a workspace raster asset.

    Use when land-cover classification is needed and the boundary is already known.
    This returns a categorical land-cover raster, not satellite imagery.
    Do not use for non-WorldCover land-cover sources; use `web_search` plus
    `run_python` if the source or provider is different.

    Args:
            boundary_asset_id: Asset ID of the boundary geometry to use as the AOI.
            save_name: Output asset name.
            year: ESA WorldCover year. Supported values: 2020 or 2021.

    Returns:
        ToolResult: A standardized raster asset for the requested ESA WorldCover layer.
    """
    try:
        session_id = sdk_runtime.get_session_id()
        from app.core.agents.tools.asset_access import resolve_asset_local_file
        from osgeo import gdal
        import planetary_computer

        if year not in {2020, 2021}:
            return ToolResult(
                message="ESA WorldCover year must be 2020 or 2021.",
                status="FAILURE",
                payload={},
            )

        _report_phase("Loading the selected area...", 5)

        boundary_path = resolve_asset_local_file(
            boundary_asset_id,
            session_id,
            preferred_file_format="geoparquet",
        )
        boundary = gpd.read_parquet(boundary_path)
        if boundary.empty:
            return ToolResult(message="Boundary asset is empty.", status="FAILURE", payload={})
        if boundary.crs is None:
            return ToolResult(message="Boundary asset has no CRS.", status="FAILURE", payload={})

        boundary_4326 = boundary.to_crs("EPSG:4326")
        bounds = tuple(boundary_4326.total_bounds.tolist())
        minx, miny, maxx, maxy = bounds

        _report_phase("Finding land cover data...", 12)

        items = _planetary_computer_search_items(
            "esa-worldcover",
            bbox=[minx, miny, maxx, maxy],
            datetime_range=f"{year}-01-01/{year}-12-31",
        )
        if not items:
            return ToolResult(
                message=f"No ESA WorldCover {year} tiles found for the requested boundary.",
                status="FAILURE",
                payload={},
            )

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=8) as pool:
            signed_items = list(pool.map(planetary_computer.sign, items))
        map_urls: list[str] = []
        for item in signed_items:
            asset = item.assets.get("map")
            href = asset.href if asset else None
            if href:
                map_urls.append(href)
        map_urls = list(dict.fromkeys(map_urls))
        if not map_urls:
            return ToolResult(
                message="ESA WorldCover tiles were found but no raster asset was available.",
                status="FAILURE",
                payload={},
            )

        session_dir = get_current_workspace(session_id)
        tmp_dir = session_dir / "_tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        work_dir = tmp_dir / f"worldcover_{uuid6.uuid7()}"
        work_dir.mkdir(parents=True, exist_ok=True)

        try:
            _report_phase(f"Loading overlapping land cover tiles ({len(map_urls)})...", 30)
            tmp_raster = work_dir / f"worldcover_{uuid6.uuid7()}.tif"
            cutline_path = work_dir / "worldcover_cutline.geojson"
            boundary_4326.to_file(cutline_path, driver="GeoJSON")

            _report_phase("Focusing on the selected area...", 50)
            gdal.UseExceptions()
            warp_options = gdal.WarpOptions(
                format="GTiff",
                outputBounds=[minx, miny, maxx, maxy],
                dstSRS="EPSG:4326",
                cropToCutline=True,
                cutlineDSName=str(cutline_path),
                cutlineLayer=cutline_path.stem,
                multithread=True,
                creationOptions=[
                    "TILED=YES",
                    "COMPRESS=DEFLATE",
                    "BIGTIFF=IF_SAFER",
                ],
                warpOptions=["NUM_THREADS=ALL_CPUS"],
            )
            out_ds = gdal.Warp(str(tmp_raster), map_urls, options=warp_options)
            if out_ds is None:
                raise RuntimeError(f"GDAL Warp failed: {gdal.GetLastErrorMsg()}")
            out_ds.FlushCache()
            out_ds = None

            with rasterio.open(tmp_raster) as src:
                if src.width == 0 or src.height == 0:
                    return ToolResult(
                        message="No ESA WorldCover data overlapped the requested boundary.",
                        status="FAILURE",
                        payload={},
                    )

            _report_phase("Saving the land cover data...", 75)

            asset_id = str(uuid6.uuid7())
            effective_name = save_name or "esa_worldcover"
            raster_result = preprocess_raster_asset(
                file_path=tmp_raster,
                optimized_dir=session_dir,
                root_asset_id=asset_id,
                asset_name=Path(effective_name).stem,
                report_progress=sdk_runtime.context.report_progress if sdk_runtime.context else None,
            )

            return ToolResult(
                message=f"Downloaded ESA WorldCover {year} for boundary {boundary_asset_id}",
                payload={
                    "output": Path(effective_name).stem,
                    "year": year,
                    "tiles_used": len(map_urls),
                    "bounds_wgs84": list(bounds),
                },
                artifacts=raster_result.artifacts,
            )
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
    except Exception as e:
        logger.error(f"ESA WorldCover download failed: {e}", exc_info=True)
        message = str(e)
        if "maximum allowed time" in message.lower():
            message = (
                "ESA WorldCover discovery timed out upstream on Planetary Computer after automatic retries. "
                "Please retry in a moment."
            )
        else:
            message = f"ESA WorldCover download failed: {e}"
        return ToolResult(message=message, status="FAILURE", payload={})




@internal_tool(
    is_background=True,
    failure_hint="If the URL requires authentication, pagination, or dynamic construction, use `run_python` instead. Verify the URL is publicly accessible and directly points to a file.",
)
def download_file(url: str, save_name: str | None, ingestion_type: str | None = None):
    """Download a direct file URL and save it as a workspace asset.

    Use only for direct, unauthenticated file URLs.
    Do not use for HTML pages, APIs, paginated sources, or login-gated downloads.
    Supported vector inputs are limited to Shapefile (.shp with required sidecars), GeoJSON (.geojson/.json), and FlatGeobuf (.fgb/.flatgeobuf).
    Supported raster inputs are GeoTIFF (.tif/.tiff).
    Supported tabular inputs are Parquet (.parquet) and CSV (.csv).
    ZIP archives are accepted and extracted if they contain supported GIS or tabular files.

    Args:
            url: Direct link to the file.
            save_name: Display name for the resulting asset.
            ingestion_type: Optional hint for file type handling (e.g., "shapefile").

    Returns:
        ToolResult: A downloaded workspace asset.
    """
    from pathlib import Path
    from urllib.parse import urlparse
    from uuid import UUID
    import httpx

    from app.constants.assets import AssetKind
    from app.constants.formats import FORMAT_REGISTRY, get_rule_for_extension
    from app.services.gis.raster import preprocess_raster_asset
    from app.services.gis.vector import preprocess_vector_asset
    from app.sdk import db as sdk_db
    from app.utils.file_handling import infer_asset_kind, sanitize_filename
    from app.utils.files import get_current_workspace, get_shapefile_components

    try:
        session_id = sdk_runtime.get_session_id()
        _report_phase("Starting...", 5)

        session = sdk_db.get_session(session_id)
        if not session or not session.get("user_id"):
            return ToolResult(message="Download failed: session not found", status="FAILURE", payload={})
        parsed = urlparse(url)
        url_ext = Path(parsed.path).suffix  # e.g. ".zip", ".geojson", ""
        filename = save_name or Path(parsed.path).name or "download"
        if not filename or filename == "download":
            filename = "downloaded_file"
        # If save_name was given without an extension, inherit it from the URL
        if save_name and not Path(filename).suffix and url_ext:
            filename = filename + url_ext
        filename = sanitize_filename(filename)

        # Block unsupported formats before any network I/O.
        # .zip is allowed through — its contents are validated after extraction.
        _check_ext = url_ext.lower() if url_ext else ""
        if ingestion_type:
            _fmt = FORMAT_REGISTRY.get(ingestion_type)
            if not _fmt or not _fmt.can_ingest:
                _supported = ", ".join(sorted(f.format_id for f in FORMAT_REGISTRY.values() if f.can_ingest))
                return ToolResult(
                    message=f"Download failed: format '{ingestion_type}' is not supported. Supported formats: {_supported}.",
                    status="FAILURE",
                    payload={},
                )
        elif _check_ext and _check_ext != ".zip":
            _fmt = get_rule_for_extension(_check_ext)
            if _fmt is None or not _fmt.can_ingest:
                _supported_exts = sorted({
                    ext
                    for f in FORMAT_REGISTRY.values() if f.can_ingest
                    for ext in ([f.primary_extension] + list(f.alternate_extensions))
                })
                return ToolResult(
                    message=f"Download failed: file type '{_check_ext}' is not supported. Supported extensions: {', '.join(_supported_exts)}.",
                    status="FAILURE",
                    payload={},
                )

        session_dir = get_current_workspace(session_id)
        tmp_dir = session_dir / "_tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / filename

        _report_phase("Loading file...", 25)
        with httpx.stream(
            "GET",
            url,
            follow_redirects=True,
            timeout=httpx.Timeout(60.0, connect=10.0),
            headers={"User-Agent": "griidai"},
        ) as resp:
            resp.raise_for_status()
            if not save_name:
                content_disp = resp.headers.get("content-disposition") or resp.headers.get("Content-Disposition")
                if content_disp and "filename=" in content_disp:
                    raw = content_disp.split("filename=", 1)[1].strip().strip('"').strip("'")
                    if raw:
                        filename = sanitize_filename(raw)
                        tmp_path = tmp_dir / filename
            with open(tmp_path, "wb") as f:
                for chunk in resp.iter_bytes():
                    if chunk:
                        f.write(chunk)

        _report_phase("File loaded. Checking...", 60)

        rule = FORMAT_REGISTRY.get(ingestion_type) if ingestion_type else None

        if tmp_path.suffix.lower() in {".rar"}:
            return ToolResult(
                message="Download failed: RAR archives are not supported. Provide a ZIP or individual files instead.",
                status="FAILURE",
                payload={},
            )

        if tmp_path.suffix.lower() == ".zip":
            import zipfile
            extract_dir = tmp_dir / (tmp_path.stem + "_extracted")
            extract_dir.mkdir(parents=True, exist_ok=True)

            _report_phase("Extracting archive...", 70)

            with zipfile.ZipFile(tmp_path, "r") as zf:
                zf.extractall(extract_dir)

            # Flatten — collect all files recursively, skip __MACOSX junk
            all_extracted = [
                p for p in extract_dir.rglob("*")
                if p.is_file() and "__MACOSX" not in p.parts and not p.name.startswith(".")
            ]

            # Find supported GIS files by extension
            supported_exts = {
                ext for rule in FORMAT_REGISTRY.values()
                if rule.can_ingest
                for ext in ([rule.primary_extension] + list(getattr(rule, "alternate_extensions", [])))
            }
            gis_files = [p for p in all_extracted if p.suffix.lower() in supported_exts]

            if not gis_files:
                return ToolResult(
                    message="Download failed: ZIP contains no supported GIS or tabular files.",
                    status="FAILURE",
                    payload={},
                )

            # Prefer shapefile if present, else take the first supported file
            shp_files = [p for p in gis_files if p.suffix.lower() == ".shp"]
            tmp_path = shp_files[0] if shp_files else gis_files[0]
            filename = tmp_path.name

        kind = rule.kind if rule else infer_asset_kind([tmp_path.name])

        if kind is None:
            ext = tmp_path.suffix.lower() or "(no extension)"
            return ToolResult(
                message=f"Download failed: unsupported file type '{ext}'. Only GIS and tabular formats are supported.",
                status="FAILURE",
                payload={},
            )

        if tmp_path.suffix.lower() == ".shp":
            components = get_shapefile_components(tmp_path.parent, tmp_path.stem)
            required = FORMAT_REGISTRY.get("shapefile")
            required_exts = set(required.required_extensions) if required else {".shx", ".dbf", ".prj"}
            present_exts = {p.suffix.lower() for p in components}
            missing = [ext for ext in required_exts if ext not in present_exts]
            if missing:
                return ToolResult(
                    message=f"Download failed: Shapefile missing sidecars {missing}.",
                    status="FAILURE",
                    payload={},
                )

        asset_id = str(uuid6.uuid7())
        display_name = tmp_path.stem

        if kind == AssetKind.RASTER:
            _report_phase("Processing raster asset...", 85)
            raster_result = preprocess_raster_asset(
                file_path=tmp_path,
                optimized_dir=session_dir,
                root_asset_id=asset_id,
                asset_name=display_name,
                report_progress=sdk_runtime.context.report_progress if sdk_runtime.context else None,
            )
            return ToolResult(
                message=f"Downloaded raster from {url}",
                payload={"output": display_name},
                artifacts=raster_result.artifacts,
            )

        if kind == AssetKind.VECTOR:
            _report_phase("Processing vector asset...", 85)
            vector_result = preprocess_vector_asset(
                file_path=tmp_path,
                optimized_dir=session_dir,
                root_asset_id=asset_id,
                asset_name=display_name,
                pmtiles_dir=session_dir,
                report_progress=sdk_runtime.context.report_progress if sdk_runtime.context else None,
            )
            return ToolResult(
                message=f"Downloaded vector from {url}",
                payload={"output": display_name},
                artifacts=vector_result.artifacts,
            )

        return ToolResult(
            message=f"Download failed: file type '{tmp_path.suffix.lower()}' is not supported for download ingestion.",
            status="FAILURE",
            payload={},
        )
    except Exception as e:
        return ToolResult(message=f"Download failed: {str(e)}", status="FAILURE", payload={})


@internal_tool(
    is_background=True,
    failure_hint="Verify the asset exists, has a valid geometry column, and the specified field contains non-null values. Use `get_dataset_metadata` and `query_dataset` to inspect the asset before retrying.",
)
async def generate_choropleth_map(
    asset_id: AssetID,
    column: str,
    map_name: str,
    map_type: str = "binned",
    normalize_mode: str = "none",
    normalize_by: str | None = None,
    color_scheme: str = "YlOrRd",
    num_bins: int = 5,
):
    """Generate a choropleth map visualization for a vector dataset based on a column.

    This tool calculates classification intervals (breaks) for the specified column and
    generates a server-side visualization configuration. It handles both raw numeric
    data and normalized rates/densities.

    Parameter choice heuristics:
        - Use ``binned`` by default for most numeric attributes such as counts, scores,
          or ranked values.
        - Use ``gradient`` for genuinely continuous values where intermediate changes
          are analytically meaningful, such as index-like measures.
        - Use ``categorical`` for discrete classes, labels, or codes.
        - Use normalization only when the analytical intent is a rate or density rather
          than a raw count.
        - If ``normalize_mode="divide"``, ``normalize_by`` must name the denominator
          column.
        - Use a readable, specific ``map_name`` following
          ``[Dataset Name] — [Column] ([Map Type])`` when possible.
        - If the user asks to visualize a dataset without naming a column, the caller
          should inspect the schema first and choose the most analytically relevant
          column instead of blindly using the first numeric field.

    Args:
        asset_id: The asset alias of the vector asset (GeoParquet) to visualize.
        column: The column in the dataset to use for color encoding.
        map_name: A human-readable title for the resulting map.
        map_type: The classification strategy. Options:
            - "binned": Ranged numeric data with discrete intervals (standard).
            - "gradient": Continuous numeric data with a smooth transition.
            - "categorical": Distinct labels or categories (strings or IDs).
        normalize_mode: The normalization strategy to handle raw counts. Options:
            - "none": Use the raw column values directly.
            - "per_area": Divide column by geometry area (density).
            - "per_length": Divide column by geometry length (linear density).
            - "divide": Divide column by another column (e.g., rate per capita).
        normalize_by: The column name to use as the denominator if normalize_mode is "divide".
        color_scheme: The color palette to apply (standard Matplotlib/ColorBrewer names).
            Examples: "viridis", "magma", "plasma", "YlOrRd", "Set1" (for categorical).
        num_bins: Number of classification intervals (2–10). Defaults to 5.
            Use fewer bins (3–4) for simple patterns, more (6–9) for fine-grained distinctions.
    """
    def report(msg, p=None):
        _report_phase(msg, p)

    try:
        session_id = sdk_runtime.get_session_id()
        _raw_aliases = getattr(sdk_runtime.context, "asset_aliases", {}) or {}
        _choro_uuid_to_alias = {v: k for k, v in _raw_aliases.items()}

        map_uuid = str(uuid6.uuid7())

        # 1. Resolve Data Source (Flat Model) via DB Proxy
        from app.sdk import db as sdk_db
        try:
            resolved = sdk_db.resolve_asset_sql_for_tool(asset_id, session_id)
            read_func = resolved.get("read_func")
            if not read_func:
                raise ValueError(f"Asset {asset_id} not found")
            
            # 🚀 GUARD: Vector Only
            from app.constants.assets import AssetKind
            if resolved.get("kind") != AssetKind.VECTOR:
                return ToolResult(
                    message=f"Visualization failed: '{resolved.get('kind', 'this asset')}' cannot be used for thematic mapping. Thematic maps are supported for vector datasets only.",
                    status="FAILURE"
                )
        except ValueError as e:
            return ToolResult(message=str(e), status="FAILURE")

        report("Locating visualization data...")

        if resolved.get("status") == "processing":
            raise RuntimeError("Visualization is still being generated. Please try again in a few seconds.")

        # 🚀 DETERMINISTIC RESOLUTION (ID-as-Path)
        from app.utils.files import asset_gcs_path
        pm_metadata = resolved.get("physical_metadata") or {}

        # 2. Generate Paint Rules using Feature State (Recursive DuckDB Stats)
        report(f"Calculating {map_type} statistics for '{column}'...")
        target_meta = resolved.get("target_metadata") or {}

        try:
            from app.services.gis.vector.thematic import (
                compute_choropleth_paint_and_legend,
                feature_state_visible_opacity,
            )
            from app.services.duckdb_service import duckdb_service

            geom_expr = duckdb_service.get_geometry_expression(target_meta)
            if not geom_expr or '""' in str(geom_expr):
                # Fall back to the underlying asset metadata if the target metadata is incomplete.
                geom_expr = duckdb_service.get_geometry_expression(pm_metadata)
            
            source_crs = target_meta.get("crs") or pm_metadata.get("crs")
            bounds_wgs84 = target_meta.get("bounds_wgs84") or pm_metadata.get("bounds_wgs84")
            
            paint, legend = await compute_choropleth_paint_and_legend(
                read_func=read_func,
                column=column,
                map_type=map_type,
                classification_method="jenks",
                num_bins=num_bins,
                color_scheme=color_scheme,
                normalize_mode=normalize_mode,
                normalize_by=normalize_by,
                geom_expr=geom_expr,
                source_crs=source_crs,
                bounds_wgs84=bounds_wgs84,
            )
        except Exception as e:
            logger.error(f"Choropleth Stats Failed: {e!r}")
            raise RuntimeError(f"Failed to compute thematic statistics: {e!r}")

        # 3. Construct Secure Tile URL and Data URL
        # ALL vector layers now use high-performance static PMTiles.
        files = resolved.get("files") or []
        
        pm_file = next(
            (
                f for f in files
                if f.get("file_format") == "pmtiles"
                and f.get("status") == "active"
                and not f.get("deleted_at")
            ),
            None,
        )

        if not pm_file:
            raise RuntimeError(f"No active PMTiles found for asset {asset_id}. Static tiles are required.")

        pm_path = pm_file.get("storage_path") or pm_file.get("path")
        if not pm_path:
            raise RuntimeError(f"PMTiles path missing for asset {asset_id}")
        from app.services.gis.vector.tile_layer import resolve_tile_source_layer
        source_layer = resolve_tile_source_layer(
            pmtiles_file=pm_file,
            pmtiles_meta=pm_metadata,
            asset_id=resolved.get("physical_id"),
        )

        from app.constants.assets import PRIMARY_FID
        join_field = target_meta.get("join_field", PRIMARY_FID)

        # 4. Build geometry-aware layers
        from app.services.gis.vector.metadata import resolve_render_geometry_type
        geom_type = (resolve_render_geometry_type(pm_metadata, target_meta) or "Polygon").lower()
        is_point = "point" in geom_type
        is_line = "line" in geom_type or "linestring" in geom_type

        if is_point:
            render_layers = [
                {
                    "id": f"{map_uuid}-circle",
                    "id_raw": map_uuid,
                    "type": "circle",
                    "source": map_uuid,
                    "source-layer": source_layer,
                    "layout": {},
                    "paint": {
                        "circle-color": paint,
                        "circle-radius": 6,
                        "circle-opacity": feature_state_visible_opacity(0.85),
                        "circle-stroke-width": 1,
                        "circle-stroke-color": "#ffffff",
                    },
                }
            ]
        elif is_line:
            render_layers = [
                {
                    "id": f"{map_uuid}-line",
                    "id_raw": map_uuid,
                    "type": "line",
                    "source": map_uuid,
                    "source-layer": source_layer,
                    "layout": {},
                    "paint": {
                        "line-color": paint,
                        "line-width": 2,
                        "line-opacity": feature_state_visible_opacity(0.85),
                    },
                }
            ]
        else:
            render_layers = [
                {
                    "id": f"{map_uuid}-fill",
                    "id_raw": map_uuid,
                    "type": "fill",
                    "source": map_uuid,
                    "source-layer": source_layer,
                    "layout": {},
                    "paint": {
                        "fill-color": paint,
                        "fill-opacity": feature_state_visible_opacity(0.7),
                    },
                },
                {
                    "id": f"{map_uuid}-outline",
                    "id_raw": map_uuid,
                    "type": "line",
                    "source": map_uuid,
                    "source-layer": source_layer,
                    "layout": {},
                    "paint": {"line-color": "#ffffff", "line-width": 0.5, "line-opacity": 0.5},
                },
            ]

        # 5. Save MapConfig
        maplibre = {
            "sources": {
                map_uuid: {
                    "type": "vector",
                    "scheme": "xyz",
                    "minzoom": (pm_metadata.get("minzoom", 0)),
                    "maxzoom": (pm_metadata.get("maxzoom", 22)),
                    "bounds_wgs84": pm_metadata.get("bounds_wgs84"),
                }
            },
            "layers": render_layers,
        }

        config_payload = {
            "id": map_uuid,
            "name": map_name,
            "asset_id": str(asset_id),
            "tile_source_layer": source_layer,
            "join_field": join_field,
            "pmtiles_asset": pm_path,
            "column": column,
            "geometry_types": [geom_type],
            "maplibre": maplibre,
            "legend": legend,
            "classification_method": "jenks",
            "normalize_mode": normalize_mode,
            "normalize_by": normalize_by,
            "map_type": map_type,
            "num_bins": num_bins,
            "color_scheme": color_scheme,
            "opacity": 0.7,
        }

        # 🚀 Use SDK db proxy
        sdk_db.create_map_config(
            id=UUID(map_uuid),
            session_id=str(session_id),
            asset_id=asset_id,
            name=map_name,
            config=config_payload,
        )

        report("Map ready", 100)
        return ToolResult(
            message=f"Choropleth map '{map_name}' generated successfully",
            payload={
                "map_id": map_uuid,
                "asset_id": _choro_uuid_to_alias.get(str(asset_id), str(asset_id)),
                "column": column,
                "map_type": map_type,
            }
        )
    except Exception as e:
        logger.error(f"Choropleth generation failed: {e!r}", exc_info=True)
        return ToolResult(message=f"Failed to generate map: {e!r}", status="FAILURE")
