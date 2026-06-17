"""Centralized raster visualization utilities.

Single source of truth for raster render semantics, visual config extraction,
and TiTiler param serialization.
"""

from urllib.parse import urlencode


def is_discrete_colormap(colormap) -> bool:
    """True for dict (class IDs) or list (value ranges) — both need NEAREST resampling."""
    return isinstance(colormap, (dict, list))


def normalize_colormap_input(colormap):
    """Normalize colormap input into dict/list (custom) or str (named), or None."""
    if colormap is None:
        return None
    if isinstance(colormap, (dict, list)):
        return colormap
    if isinstance(colormap, str):
        s = colormap.strip()
        # Strip wrapping quotes if present
        if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
            s = s[1:-1].strip()
        # Strip common "colormap=" prefix
        if s.lower().startswith("colormap="):
            s = s.split("=", 1)[1].strip()
        # Attempt JSON parse for dict/list inputs
        if s.startswith("{") or s.startswith("["):
            try:
                import json

                parsed = json.loads(s)
                if isinstance(parsed, (dict, list)):
                    return parsed
            except Exception:
                # Fall through to treat as string name
                pass
        return s
    return colormap


def is_valid_colormap_name(name: str) -> bool:
    """Return True if the name is a known colormap, else False."""
    from app.utils.colors import is_valid_colormap

    return is_valid_colormap(name)


def _is_rgb_bands(bands: list[dict] | None) -> bool:
    if not bands or len(bands) < 3:
        return False
    first_three = [
        ((b or {}).get("colorInterpretation") or "").strip().lower()
        for b in bands[:3]
    ]
    return first_three == ["red", "green", "blue"]


def cog_overview_resampling(colormap) -> str:
    """Return NEAREST for discrete classification maps, AVERAGE for continuous.

    Discrete colormaps (class IDs or value-range lists) must use NEAREST overview
    resampling. AVERAGE would produce fractional values (1.5, 2.3…) that don't match
    integer colormap keys → transparent patches at low zoom levels.
    """
    return "NEAREST" if is_discrete_colormap(colormap) else "AVERAGE"


def dict_colormap_to_rasterio_colormap(colormap: dict) -> dict:
    """Convert platform dict colormap {class_id: [R,G,B,A]} to rasterio write_colormap format {int: (R,G,B,A)}."""
    return {int(k): tuple(int(c) for c in v[:4]) for k, v in colormap.items()}


def gdal_color_table_to_dict_colormap(color_table: dict, nodata_sentinel: int | None = None) -> dict | None:
    """Convert rasterio colormap dict {int: (R,G,B,A)} to platform dict colormap.

    Filters out:
    - The nodata sentinel entry, if explicitly provided
    - Fully transparent entries (alpha == 0)

    Returns None if no meaningful entries found.
    """
    result = {
        k: list(v)
        for k, v in color_table.items()
        if v[3] > 0 and (nodata_sentinel is None or k != nodata_sentinel)
    }
    return result or None


def build_visual_definition(asset_meta: dict) -> dict:
    """Build the active visual config for physical COGs."""
    visual: dict = {}
    visuals = (asset_meta or {}).get("visuals") or {}
    raster_facts = (asset_meta or {}).get("raster_facts") or {}

    # Default to the first visible bands to avoid rendering every band of a
    # large multiband raster into a PNG.
    bands_count = raster_facts.get("bands_count") or 0
    if bands_count >= 3:
        visual["bidx"] = [1, 2, 3]
    elif bands_count in (1, 2):
        visual["bidx"] = [1]

    # Use `is not None` (not `or`) so falsy-but-valid values like nodata=0 are preserved.
    nodata = raster_facts.get("nodata")

    if nodata is not None:
        visual["nodata"] = nodata

    return visual


def _nodata_is_safe_for_dtype(nodata, dtype) -> bool:
    if nodata is None or dtype is None:
        return False

    dtype_str = str(dtype).strip().lower()
    int_ranges = {
        "uint8": (0, 255),
        "int8": (-128, 127),
        "uint16": (0, 65535),
        "int16": (-32768, 32767),
        "uint32": (0, 4294967295),
        "int32": (-2147483648, 2147483647),
        "uint64": (0, 18446744073709551615),
        "int64": (-9223372036854775808, 9223372036854775807),
    }
    if dtype_str not in int_ranges:
        return dtype_str in {"float32", "float64"}

    lo, hi = int_ranges[dtype_str]
    try:
        value = float(nodata)
    except (TypeError, ValueError):
        return False
    return lo <= value <= hi


def build_render_contract(asset_meta: dict) -> dict:
    """Build the canonical raster render contract used by backend and frontend."""
    asset_meta = dict(asset_meta or {})
    render = build_visual_definition(asset_meta)
    raster_facts = asset_meta.get("raster_facts") or {}
    bands = asset_meta.get("bands") or []

    render.pop("colormap", None)

    dtype = raster_facts.get("dtype")
    nodata = raster_facts.get("nodata")

    if _is_rgb_bands(bands):
        render_type = "rgb"
        render["bidx"] = [1, 2, 3]
        render["resampling"] = "bilinear"
        dtype_str = str(dtype or "").strip().lower()
        if dtype_str != "byte":
            # Non-Byte RGB (e.g. UInt16 Sentinel-2): TiTiler would normalise against
            # the full dtype range (0-65535) producing near-black imagery. Use stored
            # per-band stats instead, falling back to live stats if unavailable.
            rescale_ranges: list[str] = []
            for idx in [1, 2, 3]:
                b = next(
                    (b for b in bands if (b or {}).get("band") == idx or (b or {}).get("index") == idx),
                    None,
                )
                b_min = (b or {}).get("min")
                b_max = (b or {}).get("max")
                if b_min is not None and b_max is not None and b_max > b_min:
                    rescale_ranges.append(f"{b_min},{b_max}")
                else:
                    rescale_ranges = []
                    break
            if rescale_ranges:
                render["rescale"] = rescale_ranges
    elif is_paletted_bands(bands):
        render_type = "paletted"
        render["resampling"] = "nearest"
    else:
        render_type = "continuous"
        render["resampling"] = "bilinear"

    if not _nodata_is_safe_for_dtype(nodata, dtype):
        render.pop("nodata", None)

    needs_statistics = render_type == "rgb" and "rescale" not in render and str(dtype or "").strip().lower() != "byte"
    if render_type == "continuous":
        dtype_str = str(dtype or "").strip().lower()
        # GDAL integer type names (as returned by rasterio band info)
        _integer_dtypes = {"byte", "uint16", "int16", "uint32", "int32", "uint64", "int64"}
        if dtype_str and dtype_str not in _integer_dtypes:
            # Float rasters: always use live p2/p98 stats to handle outlier skew
            needs_statistics = True
        elif dtype_str in _integer_dtypes:
            # Integer rasters: prefer stored band min/max (GDAL standard — actual data
            # range is authoritative for integer types). Only fall back to live stats
            # when stored stats are genuinely missing or have zero-width range.
            bidx_to_render = render.get("bidx") or [1]
            rescale_ranges: list[str] = []
            for idx in bidx_to_render:
                b = next(
                    (b for b in bands if (b or {}).get("band") == idx or (b or {}).get("index") == idx),
                    None,
                )
                b_min = (b or {}).get("min")
                b_max = (b or {}).get("max")
                if b_min is not None and b_max is not None and b_max > b_min:
                    rescale_ranges.append(f"{b_min},{b_max}")
                else:
                    # Stored stats missing or degenerate — fall back to live fetch
                    needs_statistics = True
                    rescale_ranges = []
                    break
            if rescale_ranges and not needs_statistics:
                render["rescale"] = rescale_ranges

    render["render_type"] = render_type
    render["needs_statistics"] = needs_statistics
    return render or {}


def build_render_config(asset_meta: dict) -> dict:
    """Backward-compatible alias for the canonical render contract."""
    contract = build_render_contract(asset_meta)
    return {
        k: v
        for k, v in contract.items()
        if k in {"bidx", "nodata", "resampling"}
    }


def is_paletted_bands(bands: list[dict] | None) -> bool:
    """Return True when any band is palette-indexed and should use embedded colors."""
    if not bands:
        return False
    for b in bands:
        ci = (b or {}).get("colorInterpretation")
        if isinstance(ci, str) and "palette" in ci.lower():
            return True
    return False


def serialize_titiler_params(render_config: dict, *, bands: list[dict] | None = None) -> str:
    """Serialize canonical raster render config into a non-empty TiTiler query string.

    Renderable rasters should always get an explicit render contract from the backend.
    """
    params = dict(render_config or {})
    parts: list[tuple[str, str]] = []

    for b in params.get("bidx") or []:
        parts.append(("bidx", str(b)))

    render_type = (params.get("render_type") or "").strip().lower()
    colormap = normalize_colormap_input(params.get("colormap"))
    if render_type in {"discrete", "paletted"}:
        is_discrete = True
    elif render_type == "continuous":
        is_discrete = False
    else:
        is_discrete = is_discrete_colormap(colormap)
    paletted = render_type == "paletted" or is_paletted_bands(bands)

    if isinstance(colormap, str):
        parts.append(("colormap_name", colormap))

    parts.append(("resampling", "nearest" if is_discrete or paletted else "bilinear"))

    if "nodata" in params:
        parts.append(("nodata", str(params["nodata"])))

    for r in params.get("rescale") or []:
        parts.append(("rescale", str(r)))

    return urlencode(parts)
