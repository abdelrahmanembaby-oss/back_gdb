"""CRS helpers for vector processing."""

from __future__ import annotations

import json
import re
from typing import Any, Optional

from app.core.logging import logger


def reproject_bounds_to_wgs84(bounds: list, crs) -> Optional[list]:
    """Reproject [xmin, ymin, xmax, ymax] to WGS84 [west, south, east, north]."""
    if not bounds or bounds[0] is None:
        return None
    try:
        from pyproj import Transformer, CRS as ProjCRS

        if isinstance(crs, dict):
            src_crs = ProjCRS.from_user_input(json.dumps(crs))
        else:
            src_crs = ProjCRS.from_user_input(crs)

        dst_crs = ProjCRS.from_user_input("EPSG:4326")
        transformer = Transformer.from_crs(src_crs, dst_crs, always_xy=True)
        xmin, ymin, xmax, ymax = transformer.transform_bounds(
            bounds[0], bounds[1], bounds[2], bounds[3]
        )
        return [
            round(max(-180.0, min(xmin, xmax)), 6),
            round(max(-90.0, min(ymin, ymax)), 6),
            round(min(180.0, max(xmin, xmax)), 6),
            round(min(90.0, max(ymin, ymax)), 6),
        ]
    except Exception as e:
        logger.warning(f"WGS84 reprojection failed: {e}")
        return None


def normalize_crs(raw_crs) -> Optional[str]:
    """Normalize CRS input to a canonical authority string when possible."""
    if raw_crs is None:
        return None
    try:
        from pyproj import CRS as ProjCRS

        if isinstance(raw_crs, dict):
            crs_obj = ProjCRS.from_user_input(json.dumps(raw_crs))
        else:
            crs_obj = ProjCRS.from_user_input(raw_crs)

        def _authority_string(candidate: ProjCRS) -> Optional[str]:
            authority = candidate.to_authority()
            if authority:
                auth_name, auth_code = authority
                if auth_name == "OGC" and auth_code == "CRS84":
                    return "EPSG:4326"
                return f"{auth_name}:{auth_code}"
            epsg = candidate.to_epsg()
            if epsg:
                return f"EPSG:{epsg}"
            if candidate.equals(ProjCRS.from_epsg(4326)):
                return "EPSG:4326"
            return None

        normalized = _authority_string(crs_obj)
        if normalized:
            return normalized

        return crs_obj.to_wkt()
    except Exception as e:
        logger.warning(f"normalize_crs: could not parse CRS '{str(raw_crs)[:80]}': {e}")
        return None


def is_short_authority_crs(crs: str | None) -> bool:
    """Return True when the CRS is a compact authority string like ``EPSG:6438``."""
    return bool(crs and re.fullmatch(r"[A-Za-z0-9_]+:[A-Za-z0-9_.-]+", crs.strip()))


def derive_crs_display_metadata(raw_crs) -> dict[str, Any]:
    """Derive UI-friendly CRS fields without changing the stored CRS value."""
    if raw_crs is None:
        return {}

    try:
        from pyproj import CRS as ProjCRS

        if isinstance(raw_crs, dict):
            crs_obj = ProjCRS.from_user_input(json.dumps(raw_crs))
        else:
            crs_obj = ProjCRS.from_user_input(raw_crs)

        def _authority_string(candidate: ProjCRS) -> Optional[str]:
            authority = candidate.to_authority()
            if authority:
                auth_name, auth_code = authority
                if auth_name == "OGC" and auth_code == "CRS84":
                    return "EPSG:4326"
                return f"{auth_name}:{auth_code}"
            epsg = candidate.to_epsg()
            if epsg:
                return f"EPSG:{epsg}"
            if candidate.equals(ProjCRS.from_epsg(4326)):
                return "EPSG:4326"
            return None

        def _simple_type(candidate: ProjCRS) -> Optional[str]:
            if candidate.is_geographic:
                return "geographic"
            if candidate.is_projected:
                return "projected"
            type_name = (candidate.type_name or "").lower().replace(" crs", "").strip()
            return type_name or None

        def _axis_units(candidate: ProjCRS) -> Optional[str]:
            units = []
            for axis in getattr(candidate, "axis_info", []) or []:
                unit_name = (getattr(axis, "unit_name", None) or "").strip()
                if unit_name and unit_name not in units:
                    units.append(unit_name)
            if not units:
                return None
            return units[0] if len(units) == 1 else ", ".join(units)

        def _can_read_datum(candidate: ProjCRS) -> bool:
            if getattr(candidate, "is_compound", False):
                return False
            return bool(candidate.is_geographic or candidate.is_projected)

        def _datum_name(candidate: ProjCRS) -> Optional[str]:
            if not _can_read_datum(candidate):
                return None
            try:
                datum = getattr(candidate, "datum", None)
            except Exception:
                return None
            return getattr(datum, "name", None) or None

        def _celestial_body(candidate: ProjCRS) -> Optional[str]:
            body = getattr(candidate, "celestial_body", None)
            return body or "Earth"

        def _method_name(candidate: ProjCRS) -> Optional[str]:
            op = getattr(candidate, "coordinate_operation", None)
            return getattr(op, "method_name", None) or getattr(op, "name", None) or None

        derived: dict[str, Any] = {
            "crs_display_name": crs_obj.name or None,
            "crs_display_type": _simple_type(crs_obj),
            "is_compound_crs": bool(crs_obj.is_compound),
            "celestial_body": _celestial_body(crs_obj),
        }

        base_datum_name = _datum_name(crs_obj)
        if base_datum_name:
            derived["datum_name"] = base_datum_name

        if crs_obj.is_compound:
            derived["compound_crs_name"] = crs_obj.name or None

        normalized = _authority_string(crs_obj)
        if normalized and is_short_authority_crs(normalized):
            derived["crs_display_code"] = normalized

        if crs_obj.is_compound:
            sub_crs_list = list(getattr(crs_obj, "sub_crs_list", []) or [])
            horizontal = next((sub for sub in sub_crs_list if sub.is_projected or sub.is_geographic), None)
            vertical = next((sub for sub in sub_crs_list if "vertical" in (sub.type_name or "").lower()), None)

            if horizontal:
                horizontal_code = _authority_string(horizontal)
                if horizontal_code and is_short_authority_crs(horizontal_code):
                    derived["horizontal_crs_code"] = horizontal_code
                    derived["crs_display_code"] = horizontal_code
                derived["horizontal_crs_name"] = horizontal.name or None
                horizontal_type = _simple_type(horizontal)
                derived["horizontal_crs_type"] = horizontal_type
                derived["crs_display_type"] = horizontal_type or derived.get("crs_display_type")
                derived["crs_units"] = _axis_units(horizontal)
                derived["crs_method"] = _method_name(horizontal)
                derived["datum_name"] = _datum_name(horizontal) or derived.get("datum_name")
                derived["celestial_body"] = _celestial_body(horizontal) or derived.get("celestial_body")
                derived["reference_frame_type"] = horizontal_type

            if vertical:
                vertical_code = _authority_string(vertical)
                if vertical_code and is_short_authority_crs(vertical_code):
                    derived["vertical_crs_code"] = vertical_code
                derived["vertical_crs_name"] = vertical.name or None
                derived["vertical_units"] = _axis_units(vertical)

        if "crs_units" not in derived:
            derived["crs_units"] = _axis_units(crs_obj)
        if "crs_method" not in derived:
            derived["crs_method"] = _method_name(crs_obj)
        if "reference_frame_type" not in derived:
            derived["reference_frame_type"] = _simple_type(crs_obj)

        return {k: v for k, v in derived.items() if v is not None}
    except Exception as e:
        logger.warning(f"derive_crs_display_metadata: could not parse CRS '{str(raw_crs)[:80]}': {e}")
        return {}


def validate_crs(crs: Optional[str], context: str = "") -> str:
    """Fail loudly when CRS is unavailable."""
    if crs is None:
        from app.core.execution.base import DataValidationError
        raise DataValidationError(
            f"CRS could not be determined{f' for {context}' if context else ''}. "
            "Cannot proceed: reprojecting with the wrong CRS produces silently corrupt tiles. "
            "Check the source file's embedded CRS metadata."
        )
    return crs
