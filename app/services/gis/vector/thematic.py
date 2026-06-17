from __future__ import annotations

from typing import Any

import numpy as np
from pyproj import CRS as ProjCRS

from app.services.duckdb_service import duckdb_service
from app.services.gis.vector.crs import normalize_crs
from app.utils.colors import get_colors

_METRIC_EQUAL_AREA_CRS = "EPSG:6933"
_METRIC_LENGTH_FALLBACK_CRS = "EPSG:4087"
_MISSING_NUMERIC_VALUE = -999999999.0
_MISSING_CATEGORICAL_VALUE = "__griidai_missing__"


def _bounds_center(bounds_wgs84: list[float] | None) -> tuple[float, float] | None:
    if not bounds_wgs84 or len(bounds_wgs84) != 4:
        return None
    west, south, east, north = bounds_wgs84
    if not all(isinstance(v, (int, float)) for v in bounds_wgs84):
        return None
    return ((west + east) / 2.0, (south + north) / 2.0)


def _utm_crs_for_bounds(bounds_wgs84: list[float] | None) -> str | None:
    center = _bounds_center(bounds_wgs84)
    if center is None:
        return None
    lon, lat = center
    if not (-180 <= lon <= 180 and -80 <= lat <= 84):
        return None
    zone = int((lon + 180) // 6) + 1
    zone = min(max(zone, 1), 60)
    epsg = 32600 + zone if lat >= 0 else 32700 + zone
    return f"EPSG:{epsg}"


def _local_equal_area_crs(bounds_wgs84: list[float] | None) -> str | None:
    center = _bounds_center(bounds_wgs84)
    if center is None:
        return None
    lon, lat = center
    return f"+proj=laea +lat_0={lat:.8f} +lon_0={lon:.8f} +datum=WGS84 +units=m +no_defs"


def _area_normalization_crs(source_crs: str | None, bounds_wgs84: list[float] | None) -> str:
    local_equal_area = _local_equal_area_crs(bounds_wgs84)
    return local_equal_area or _METRIC_EQUAL_AREA_CRS


def _length_normalization_crs(source_crs: str | None, bounds_wgs84: list[float] | None) -> str:
    utm_crs = _utm_crs_for_bounds(bounds_wgs84)
    return utm_crs or _METRIC_LENGTH_FALLBACK_CRS


def _metric_geometry_expr(
    geom_expr: str,
    source_crs: str | None,
    *,
    mode: str,
    bounds_wgs84: list[float] | None = None,
) -> str:
    """Return a geometry expression in metric units for area/length normalization."""
    normalized_crs = normalize_crs(source_crs) or source_crs or "EPSG:4326"

    try:
        crs_obj = ProjCRS.from_user_input(normalized_crs)
        if crs_obj.is_projected:
            axis_units = [(axis.unit_name or "").lower() for axis in crs_obj.axis_info]
            if any(unit in {"metre", "meter", "metres", "meters"} for unit in axis_units):
                return geom_expr
    except Exception:
        pass

    target_crs = (
        _area_normalization_crs(normalized_crs, bounds_wgs84)
        if mode == "per_area"
        else _length_normalization_crs(normalized_crs, bounds_wgs84)
    )
    return f"ST_Transform({geom_expr}, '{normalized_crs}', '{target_crs}', always_xy := true)"


def build_normalized_value_expr(
    *,
    column: str,
    normalize_mode: str = "none",
    normalize_by: str | None = None,
    geom_expr: str | None = None,
    source_crs: str | None = None,
    bounds_wgs84: list[float] | None = None,
) -> tuple[str, str]:
    """Return the SQL value expression and null filter for thematic computations."""
    base_expr = f'TRY_CAST("{column}" AS DOUBLE)'
    if normalize_mode == "none":
        return base_expr, f"{base_expr} IS NOT NULL"
    if normalize_mode == "divide":
        if not normalize_by:
            raise ValueError("normalize_by is required when normalize_mode=divide")
        denom_expr = f'NULLIF(TRY_CAST("{normalize_by}" AS DOUBLE), 0)'
    elif normalize_mode == "per_area":
        if not geom_expr:
            raise ValueError("geom_expr is required for per_area normalization")
        metric_geom = _metric_geometry_expr(
            geom_expr,
            source_crs,
            mode=normalize_mode,
            bounds_wgs84=bounds_wgs84,
        )
        denom_expr = f"NULLIF(TRY(ST_Area({metric_geom})), 0)"
    elif normalize_mode == "per_length":
        if not geom_expr:
            raise ValueError("geom_expr is required for per_length normalization")
        metric_geom = _metric_geometry_expr(
            geom_expr,
            source_crs,
            mode=normalize_mode,
            bounds_wgs84=bounds_wgs84,
        )
        denom_expr = f"NULLIF(TRY(ST_Length({metric_geom})), 0)"
    else:
        raise ValueError(f"Unsupported normalize_mode: {normalize_mode}")

    value_expr = f"({base_expr}) / {denom_expr}"
    return value_expr, f"{base_expr} IS NOT NULL"


def feature_state_value_expr(map_type: str) -> list[Any]:
    normalized = (map_type or "binned").lower()
    raw_expr: list[Any] = ["feature-state", "value"]
    if normalized == "categorical":
        return ["coalesce", raw_expr, _MISSING_CATEGORICAL_VALUE]
    return ["coalesce", ["to-number", raw_expr], _MISSING_NUMERIC_VALUE]


def feature_state_visible_opacity(opacity: float) -> list[Any]:
    return [
        "case",
        ["boolean", ["feature-state", "has_value"], False],
        opacity,
        0,
    ]


async def compute_choropleth_paint_and_legend(
    *,
    read_func: str,
    column: str,
    map_type: str = "binned",
    classification_method: str = "jenks",
    num_bins: int = 5,
    color_scheme: str = "YlOrRd",
    normalize_mode: str = "none",
    normalize_by: str | None = None,
    geom_expr: str | None = None,
    source_crs: str | None = None,
    bounds_wgs84: list[float] | None = None,
) -> tuple[list[Any], dict]:
    """Calculate choropleth paint rules and legend using Jenks (numeric) or Unique (categorical)."""
    map_type = (map_type or "binned").lower()
    normalize_mode = (normalize_mode or "none").lower()

    if normalize_mode not in {"none", "divide", "per_area", "per_length"}:
        raise ValueError(f"Unsupported normalize_mode: {normalize_mode}")

    def _jenks_breaks(values: list[float], num_classes: int):
        if not values or num_classes < 2:
            return values
        values = sorted(values)
        n = len(values)
        mat1 = [[0] * (num_classes + 1) for _ in range(n + 1)]
        mat2 = [[0.0] * (num_classes + 1) for _ in range(n + 1)]
        for i in range(1, num_classes + 1):
            mat1[0][i] = 1
            mat2[0][i] = 0.0
            for j in range(1, n + 1):
                mat2[j][i] = float("inf")
        v = 0.0
        for l in range(1, n + 1):
            s1 = s2 = w = 0.0
            for m in range(1, l + 1):
                i3 = l - m + 1
                val = values[i3 - 1]
                s2 += val * val
                s1 += val
                w += 1
                v = s2 - (s1 * s1) / w
                i4 = i3 - 1
                if i4 != 0:
                    for j in range(2, num_classes + 1):
                        if mat2[l][j] >= (v + mat2[i4][j - 1]):
                            mat1[l][j] = i3
                            mat2[l][j] = v + mat2[i4][j - 1]
            mat1[l][1] = 1
            mat2[l][1] = v
        k = n
        breaks = [0.0] * (num_classes + 1)
        breaks[num_classes] = values[n - 1]
        breaks[0] = values[0]
        for j in range(num_classes, 1, -1):
            id_ = int(mat1[k][j]) - 1
            breaks[j - 1] = values[id_]
            k = id_
        return breaks

    # 1. Categorical Branch
    if map_type == "categorical":
        if normalize_mode != "none":
            raise ValueError("normalize_mode is not supported for categorical maps")
        query = (
            f'SELECT "{column}", COUNT(*) AS _cnt FROM {read_func} '
            f'WHERE "{column}" IS NOT NULL GROUP BY "{column}" ORDER BY "{column}" LIMIT 50'
        )
        df_cats = await duckdb_service.query_to_df(query)
        cats = df_cats[column].tolist()
        counts = df_cats["_cnt"].tolist()
        if not cats:
            raise ValueError(f"Column '{column}' has no valid categorical data.")
        total = sum(counts) or 1
        colors = get_colors(color_scheme, len(cats), is_categorical=True)
        paint: list[Any] = ["match", feature_state_value_expr(map_type)]
        legend_items = []
        for c, col, cnt in zip(cats, colors, counts, strict=False):
            paint.extend([str(c), col])
            legend_items.append({
                "label": str(c),
                "color": col,
                "count": int(cnt),
                "pct": round(int(cnt) / total * 100, 1),
            })
        paint.append("#cccccc")
        legend = {"type": "categorical", "items": legend_items, "total": int(total)}
        return paint, legend

    # 2. Numeric Branch (Jenks Natural Breaks only)
    value_expr, value_filter = build_normalized_value_expr(
        column=column,
        normalize_mode=normalize_mode,
        normalize_by=normalize_by,
        geom_expr=geom_expr,
        source_crs=source_crs,
        bounds_wgs84=bounds_wgs84,
    )
    num_bins = max(int(num_bins), 2)

    # Fetch sample for Jenks — 3000 rows is statistically sufficient for break detection.
    # Jenks is O(n²k) in pure Python; 50k samples would take several minutes.
    # Use DuckDB reservoir sampling instead of ORDER BY random() to avoid a full-table sort.
    query = (
        f"SELECT {value_expr} AS v "
        f"FROM {read_func} WHERE {value_filter} "
        f"USING SAMPLE reservoir(3000 ROWS) REPEATABLE(42)"
    )
    df_vals = await duckdb_service.query_to_df(query)
    values = [float(v) for v in df_vals["v"].tolist() if v is not None]
    
    if not values:
        raise ValueError(f"No numeric data found in column '{column}'")

    stops = _jenks_breaks(values, num_bins)
    stops = sorted(list(set(stops)))
    
    if len(stops) < 2:
        row = await duckdb_service.run(
            f"SELECT MIN({value_expr}), MAX({value_expr}) FROM {read_func} WHERE {value_filter}",
            fetch="one",
        )
        min_v, max_v = (row[0], row[1]) if row else (None, None)
        stops = [min_v, max_v] if min_v is not None else [0, 1]

    if map_type == "gradient":
        colors = get_colors(color_scheme, len(stops))
        paint = ["interpolate", ["linear"], feature_state_value_expr(map_type)]
        legend_items = []
        for s, c in zip(stops, colors, strict=False):
            paint.extend([s, c])
            legend_items.append({"value": round(float(s), 4) if s is not None else s, "color": c})
        legend = {
            "type": "gradient",
            "items": legend_items,
            "classification": "jenks",
            "normalize_mode": normalize_mode,
            "normalize_by": normalize_by,
        }
        return paint, legend

    # binned (default)
    colors = get_colors(color_scheme, len(stops) - 1)
    paint = ["step", feature_state_value_expr(map_type), colors[0]]
    legend_items = []
    for i in range(1, len(stops)):
        lower = stops[i - 1]
        upper = stops[i]
        color = colors[i - 1]
        if i < len(stops) - 1:
            paint.extend([upper, colors[i]])
        legend_items.append({
            "range": [
                round(float(lower), 4) if lower is not None else lower,
                round(float(upper), 4) if upper is not None else upper,
            ],
            "color": color,
        })

    legend = {
        "type": "binned",
        "items": legend_items,
        "classification": "jenks",
        "normalize_mode": normalize_mode,
        "normalize_by": normalize_by,
    }
    return paint, legend
