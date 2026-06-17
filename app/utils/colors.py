"""Color palette utilities using palettable (no matplotlib dependency)."""

from typing import List
import palettable.colorbrewer as cb
import palettable.matplotlib as pmpl

_CB_TYPES = ("Sequential", "Diverging", "Qualitative")

# All valid ColorBrewer scheme names across all types
_CB_NAMES: frozenset[str] = frozenset(
    name for palette_type in _CB_TYPES for name in cb.COLOR_MAPS[palette_type].keys()
)

# All valid matplotlib palette base names (Viridis, Plasma, Inferno, Magma, etc.)
_MPL_NAMES: frozenset[str] = frozenset(
    attr.rsplit("_", 1)[0]
    for attr in dir(pmpl)
    if not attr.startswith("_") and "_" in attr and attr.rsplit("_", 1)[1].isdigit()
)

_ALL_VALID_NAMES: frozenset[str] = _CB_NAMES | _MPL_NAMES
_CANONICAL_NAME_MAP: dict[str, str] = {
    name.lower(): name for name in sorted(_ALL_VALID_NAMES, key=len, reverse=True)
}


def normalize_colormap_name(name: str | None) -> str:
    """Normalize a palette name to the canonical palettable spelling when possible."""
    raw = (name or "").strip()
    if not raw:
        return ""
    return _CANONICAL_NAME_MAP.get(raw.lower(), raw)


def _get_colorbrewer(scheme: str, n: int) -> List[str] | None:
    n_clamped = min(max(n, 3), 12)
    for palette_type in _CB_TYPES:
        if scheme not in cb.COLOR_MAPS[palette_type]:
            continue
        # Try exact n first, then step down to 3
        for n_try in range(n_clamped, 2, -1):
            try:
                return cb.get_map(scheme, palette_type, n_try).hex_colors
            except ValueError:
                continue
    return None


def _get_perceptual(scheme: str, n: int) -> List[str] | None:
    n_clamped = min(max(n, 3), 256)
    for n_try in range(n_clamped, 2, -1):
        palette = getattr(pmpl, f"{scheme}_{n_try}", None)
        if palette is not None:
            return palette.hex_colors
    return None


def get_colors(scheme: str = "YlOrRd", n_colors: int = 9, is_categorical: bool = False) -> List[str]:
    """Return a list of HEX color strings from a named color scheme.

    Supports all ColorBrewer palettes (Sequential, Diverging, Qualitative)
    and matplotlib perceptual palettes (Viridis, Plasma, Inferno, Magma, etc.).
    Falls back to YlOrRd if the scheme is not found.
    """
    scheme = normalize_colormap_name(scheme) or "YlOrRd"
    colors = _get_colorbrewer(scheme, n_colors) or _get_perceptual(scheme, n_colors)

    if not colors:
        colors = cb.get_map("YlOrRd", "Sequential", min(max(n_colors, 3), 9)).hex_colors

    # Scale up (repeat) if more colors requested than palette provides
    if n_colors > len(colors):
        colors = (colors * ((n_colors // len(colors)) + 1))[:n_colors]
    elif n_colors < len(colors) and not is_categorical:
        colors = colors[:n_colors]

    return [c.lower() for c in colors]


def is_valid_colormap(name: str) -> bool:
    """Return True if name is a known colormap."""
    return normalize_colormap_name(name) in _ALL_VALID_NAMES
