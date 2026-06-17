#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<USAGE
Build PMTiles from vector data.

Usage:
  $0 --input <path> --output <path.pmtiles> [--layer <name>] [--min-zoom <z>] [--max-zoom <z>]

Supported inputs:
  - GeoJSON/GeoJSONSeq, Shapefile, GeoPackage, KML, FlatGeobuf, and most GDAL-readable vector formats
  - MBTiles (converted directly to PMTiles)
  - PMTiles (copied)
USAGE
}

INPUT=""
OUTPUT=""
LAYER=""
MIN_ZOOM=""
MAX_ZOOM=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --input)
      INPUT="$2"
      shift 2
      ;;
    --output)
      OUTPUT="$2"
      shift 2
      ;;
    --layer)
      LAYER="$2"
      shift 2
      ;;
    --min-zoom)
      MIN_ZOOM="$2"
      shift 2
      ;;
    --max-zoom)
      MAX_ZOOM="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown argument: $1"
      usage
      exit 1
      ;;
  esac
done

if [[ -z "$INPUT" || -z "$OUTPUT" ]]; then
  usage
  exit 1
fi

if [[ ! -e "$INPUT" ]]; then
  echo "Input does not exist: $INPUT"
  exit 1
fi

need_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "Missing required command: $1"
    exit 1
  fi
}

need_cmd pmtiles

mkdir -p "$(dirname "$OUTPUT")"

input_ext="${INPUT##*.}"
input_ext="$(echo "$input_ext" | tr '[:upper:]' '[:lower:]')"

if [[ "$input_ext" == "pmtiles" ]]; then
  cp "$INPUT" "$OUTPUT"
  echo "Copied PMTiles to $OUTPUT"
  exit 0
fi

if [[ "$input_ext" == "mbtiles" ]]; then
  pmtiles convert "$INPUT" "$OUTPUT"
  pmtiles show "$OUTPUT" > "${OUTPUT}.metadata.json"
  echo "Created $OUTPUT from MBTiles"
  exit 0
fi

need_cmd ogr2ogr
need_cmd tippecanoe

if [[ -z "$LAYER" ]]; then
  LAYER="$(basename "$OUTPUT" .pmtiles | tr '-' '_' | tr ' ' '_')"
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

GEOJSONSEQ="$TMP_DIR/source.geojsonl"
MBTILES_OUT="$TMP_DIR/out.mbtiles"

echo "Normalizing vector input with ogr2ogr"
ogr2ogr \
  -f GeoJSONSeq "$GEOJSONSEQ" "$INPUT" \
  -t_srs EPSG:4326 \
  -lco RS=YES

TIPPECANOE_ARGS=(
  -o "$MBTILES_OUT"
  -l "$LAYER"
  -zg
  --drop-densest-as-needed
  --extend-zooms-if-still-dropping
  --generate-ids
  --force
  "$GEOJSONSEQ"
)

if [[ -n "$MIN_ZOOM" ]]; then
  TIPPECANOE_ARGS+=( -Z "$MIN_ZOOM" )
fi
if [[ -n "$MAX_ZOOM" ]]; then
  TIPPECANOE_ARGS+=( -z "$MAX_ZOOM" )
fi

echo "Building MBTiles with tippecanoe"
tippecanoe "${TIPPECANOE_ARGS[@]}"

echo "Converting MBTiles to PMTiles"
pmtiles convert "$MBTILES_OUT" "$OUTPUT"

pmtiles show "$OUTPUT" > "${OUTPUT}.metadata.json"

echo "PMTiles build complete: $OUTPUT"
echo "Metadata written to: ${OUTPUT}.metadata.json"
