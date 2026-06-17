# External Data Tooling Architecture

The external data stack now follows a simple split:

- Use deterministic internal tools for common, stable, repeatable acquisition workflows.
- Use direct `web_search` fallback when deterministic tools do not fit or when source selection requires research and judgment.

This avoids wasting LLM cycles rediscovering obvious sources and makes common data acquisition faster, more reliable, and easier to debug.

## Deterministic Tools

### `gadm_boundary_dataset`
Use for country administrative boundaries when the country and GADM level are known.

Examples:
- Nigeria level 0 boundary
- Kenya admin level 2

Use this when you want a full admin layer, not a single named place lookup.

### `nominatim_place_boundary`
Use for one named place or administrative boundary resolved from a human-readable name.

Examples:
- Riyadh boundary
- Lima boundary
- Tamil Nadu boundary

Use this for clipping/masking when a single place polygon is enough.

### `natural_earth_dataset`
Use for standard global reference layers with a known Natural Earth theme and scale.

Examples:
- global country boundaries
- coastlines
- rivers
- lakes
- land polygons

This is for generic reference data, not official national datasets.

### `worldpop_dataset`
Use for WorldPop 1 km aggregated population rasters when the country and year are known.

Examples:
- Nigeria population raster 2020
- Brazil population raster 2015

### `srtm_dem_dataset`
Use for DEM acquisition when a study-area boundary is already known.

Examples:
- SRTM DEM for Riyadh boundary
- SRTM terrain for an uploaded AOI polygon

This downloads the minimal required public SRTM tiles, clips them to the AOI, and standardizes the result.

### `esa_worldcover_dataset`
Use for LULC acquisition when a study-area boundary is already known.

Examples:
- ESA WorldCover for Riyadh boundary
- land cover for an uploaded AOI polygon

This fetches ESA WorldCover through the Planetary Computer access path and clips it to the AOI.

### `overture_dataset`
Use for OSM-based feature extraction — buildings, roads, POIs, land use, water.
Backed by Overture Maps Foundation (Meta/Microsoft/Amazon/TomTom), served as static GeoParquet on S3.
No Overpass API, no rate limits, no timeouts. Data refreshed quarterly from OSM.

Supported themes: `buildings`, `places`, `roads`, `land_use`, `water`.

Examples:
- buildings in Lagos
- roads in Paris
- POIs in Jakarta
- water bodies in Kenya

Either `place_name` or `bbox` must be provided.

## When To Use Web Search Fallback

Use `web_search` when the deterministic tools above do not satisfy the request.

Typical cases:
- the best source is unknown
- multiple providers are possible and the choice matters
- the request needs a specialized portal, API, STAC collection, or official government source
- the user asks for the best available source rather than a known dataset
- the workflow needs a source that is not yet covered by a dedicated internal tool
- Sentinel-2 imagery acquisition (deterministic Sentinel-2 tool removed; use fallback discovery + acquisition)

In short:
- deterministic, known workflow -> internal tool
- ambiguous, comparative, or uncovered workflow -> `web_search` fallback

## Guardrails And Limits

The tools above are deterministic, but they are not unconstrained. Agents should
understand the main operational limits and failure patterns below.

### General

- External tools are for acquisition and lightweight preparation, not arbitrary analysis.
- If a request falls outside the documented source/provider contract, prefer `web_search`
  plus `download_file` or `run_python`.
- Tool outputs are standardized into workspace assets after acquisition; some source-specific
  metadata may be normalized during preprocessing or export.

### `nominatim_place_boundary`

- Intended for a single named place or administrative boundary.
- Prefer natural place names such as `Riyadh, Saudi Arabia`; avoid qualifiers like `(city)`.
- Ambiguous or awkward place names may resolve to non-polygon place results or the wrong area.
- Uses a public Nominatim boundary lookup; availability and result quality depend on upstream data.

### `gadm_boundary_dataset`

- Intended for full administrative layers when country and level are known.
- GADM levels are country-specific. Not every country has every level from 0 to 4.
- A missing level now returns a clear availability failure, and may report the highest
  available level for that country.
- Do not use it for one named place boundary; use `nominatim_place_boundary` instead.

### `natural_earth_dataset`

- Intended for standard global reference layers, not official national datasets.
- Only supported Natural Earth themes/scales are valid.
- This is a thin deterministic wrapper around known Natural Earth distribution files.

### `worldpop_dataset`

- Returns a raster, not vector population features.
- Without `boundary_asset_id`, returns the country raster.
- With `boundary_asset_id`, clips the raster to the AOI first.
- Source is the WorldPop public distribution for years 2000–2020 only.

### `srtm_dem_dataset`

- Returns a clipped DEM raster assembled from SRTM tiles.
- Intended for AOI-based DEM acquisition, not arbitrary elevation sources.
- Supports optional `dst_crs`; if omitted, current default output behavior is used.
- Workload scales with tile count and AOI extent, not just boundary file size.

### `esa_worldcover_dataset`

- Returns a categorical land-cover raster, not satellite imagery.
- Supports years 2020 and 2021 only.
- Fetches ESA WorldCover through the Microsoft Planetary Computer STAC path.
- Workload scales with overlapping tile count and AOI extent.

### `overture_dataset`

- Returns vector features from Overture Maps, not a full OSM raw extract.
- Requires either `place_name` or `bbox`.
- Supports bounded filtering by theme, subtype, name, geometry type, and `max_features`.
- Results may be truncated when `max_features` is reached; truncation is flagged in payload.
- Theme schemas differ. Not every filter is meaningful for every theme.

### `download_file`

- Only for direct, unauthenticated file URLs.
- Do not use for HTML pages, login-gated downloads, paginated APIs, or dynamic download flows.
- Supported ingestion formats are restricted to the platform’s ingestible vector, raster, and tabular formats.
- ZIP archives are extracted and inspected for supported contents.
- RAR archives are explicitly unsupported.

### Operational Notes

- Static tier overrides exist for the heavier external acquisition tools, but runtime cost still
  depends strongly on AOI extent, tile count, remote file size, and preprocessing.
- For large or unusual jobs, `run_python` remains the escape hatch.
- When deterministic tools fail because the source/provider contract does not fit the request,
  use `web_search` to find a better source rather than forcing the wrong tool.
