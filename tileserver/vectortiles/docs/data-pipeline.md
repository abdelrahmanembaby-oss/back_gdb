# Data Engineering Pipeline for PMTiles

## Goal

Create repeatable pipelines that ingest vector data from common formats and publish optimized PMTiles for MapLibre GL JS.

## Recommended stages

1. **Ingest**
   - Source formats: GeoJSON, SHP, GPKG, KML, FlatGeobuf, MBTiles, etc.
   - Store raw source in `data/raw/` (or a raw bucket).

2. **Normalize**
   - Reproject to EPSG:4326.
   - Flatten/rename attributes to stable schema.
   - Deduplicate and validate geometry.

3. **Tile build**
   - Use Tippecanoe with zoom tuning (`-zg`, drop-densest, extend-zooms).
   - Output MBTiles.

4. **Convert + validate**
   - Convert MBTiles to PMTiles using `pmtiles convert`.
   - Validate with `pmtiles show` metadata checks.

5. **Publish**
   - Upload PMTiles to private GCS bucket.
   - Version filenames (for cache-safe rollouts), e.g. `roads_2026-02-18.pmtiles`.

6. **Activate**
   - Update map style or tileset reference in frontend.
   - Keep old PMTiles versions temporarily for rollback.

## Implemented scripts

- `pipeline/build_pmtiles.sh`
  - Converts many GDAL-supported vector formats to PMTiles.
- `pipeline/build_pmtiles_docker.sh`
  - Runs the same pipeline using a Dockerized toolchain.
- `pipeline/upload_pmtiles.sh`
  - Uploads PMTiles to private GCS and sets cache headers.

## CI/CD suggestion

- Trigger pipeline on new source data upload or on schedule.
- Publish PMTiles with immutable names.
- Promote via config change rather than replacing in-place files.
- Store build metadata (`*.metadata.json`) for observability.

