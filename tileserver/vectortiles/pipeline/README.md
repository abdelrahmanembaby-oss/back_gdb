# PMTiles Build Pipeline

## Local tool prerequisites

- `pmtiles`
- `tippecanoe`
- `ogr2ogr` (GDAL)

## Build PMTiles

```bash
./pipeline/build_pmtiles.sh \
  --input ./data/raw/roads.gpkg \
  --output ./dist/roads.pmtiles \
  --layer roads
```

## Build using Dockerized toolchain

```bash
./pipeline/build_pmtiles_docker.sh \
  --input ./data/raw/roads.gpkg \
  --output ./dist/roads.pmtiles \
  --layer roads
```

## Upload to GCS

```bash
./pipeline/upload_pmtiles.sh ./dist/roads.pmtiles gs://my-private-pmtiles-bucket/roads.pmtiles
```

