"""Shared raster resampling helpers."""

from __future__ import annotations

from osgeo import gdal

GDT_INT8 = getattr(gdal, "GDT_Int8", None)
INT_DTYPE_VALUES = tuple(
    dtype
    for dtype in (
        gdal.GDT_Byte,
        GDT_INT8,
        gdal.GDT_UInt16,
        gdal.GDT_Int16,
        gdal.GDT_UInt32,
        gdal.GDT_Int32,
        gdal.GDT_Int64,
        gdal.GDT_UInt64,
    )
    if dtype is not None
)

# GCI values that are definitively continuous (radiometric / color-space components).
# GCI_GrayIndex and GCI_Undefined are excluded — both are ambiguous.
# GCI_PanBand (17) and above were added in GDAL 3.10; getattr guards older builds.
_CONTINUOUS_GCI = frozenset(
    gci
    for gci in (
        # Standard color channels (GDAL < 3.10)
        gdal.GCI_RedBand,
        gdal.GCI_GreenBand,
        gdal.GCI_BlueBand,
        gdal.GCI_HueBand,
        gdal.GCI_SaturationBand,
        gdal.GCI_LightnessBand,
        gdal.GCI_CyanBand,
        gdal.GCI_MagentaBand,
        gdal.GCI_YellowBand,
        gdal.GCI_BlackBand,
        gdal.GCI_YCbCr_YBand,
        gdal.GCI_YCbCr_CbBand,
        gdal.GCI_YCbCr_CrBand,
        # Spectral / SAR bands (GDAL 3.10+)
        getattr(gdal, "GCI_PanBand", None),
        getattr(gdal, "GCI_CoastalBand", None),
        getattr(gdal, "GCI_RedEdgeBand", None),
        getattr(gdal, "GCI_NIRBand", None),
        getattr(gdal, "GCI_SWIRBand", None),
        getattr(gdal, "GCI_MWIRBand", None),
        getattr(gdal, "GCI_LWIRBand", None),
        getattr(gdal, "GCI_TIRBand", None),
        getattr(gdal, "GCI_OtherIRBand", None),
        getattr(gdal, "GCI_SAR_Ka_Band", None),
        getattr(gdal, "GCI_SAR_K_Band", None),
        getattr(gdal, "GCI_SAR_Ku_Band", None),
        getattr(gdal, "GCI_SAR_X_Band", None),
        getattr(gdal, "GCI_SAR_C_Band", None),
        getattr(gdal, "GCI_SAR_S_Band", None),
        getattr(gdal, "GCI_SAR_L_Band", None),
        getattr(gdal, "GCI_SAR_P_Band", None),
    )
    if gci is not None
)


def _metadata_contains_discrete_hints(metadata: dict[str, str]) -> bool:
    hint_tokens = (
        "class",
        "classification",
        "landcover",
        "land_cover",
        "thematic",
        "category",
        "categorical",
        "palette",
    )
    return any(token in f"{key}={value}".lower() for key, value in metadata.items() for token in hint_tokens)


def is_discrete_raster_dataset(dataset) -> bool:
    """Return True when a raster dataset should preserve class IDs during resampling."""
    if dataset is None or dataset.RasterCount < 1:
        return False

    band1 = dataset.GetRasterBand(1)
    if band1 is None:
        return False

    if band1.GetColorInterpretation() == gdal.GCI_PaletteIndex:
        return True
    if band1.GetColorTable() is not None or band1.GetDefaultRAT() is not None:
        return True
    category_names = band1.GetCategoryNames()
    if category_names and any((name or "").strip() for name in category_names):
        return True

    for index in range(1, dataset.RasterCount + 1):
        if dataset.GetRasterBand(index).GetColorInterpretation() in _CONTINUOUS_GCI:
            return False

    if band1.DataType in (gdal.GDT_Float32, gdal.GDT_Float64):
        return False
    nbits = int(band1.GetMetadata("IMAGE_STRUCTURE").get("NBITS", 0))
    if nbits == 1:
        return True
    scale = band1.GetScale()
    offset = band1.GetOffset()
    if scale not in (None, 1.0) or offset not in (None, 0.0):
        return False

    metadata: dict[str, str] = {}
    metadata.update(dataset.GetMetadata() or {})
    metadata.update(band1.GetMetadata() or {})
    if _metadata_contains_discrete_hints(metadata):
        return True

    return False


def is_discrete_raster_band(band) -> bool:
    """Return True when a band should preserve class IDs during resampling."""
    if band is None:
        return False
    if band.GetColorInterpretation() == gdal.GCI_PaletteIndex:
        return True
    if band.GetColorTable() is not None or band.GetDefaultRAT() is not None:
        return True
    category_names = band.GetCategoryNames()
    if category_names and any((name or "").strip() for name in category_names):
        return True
    if band.GetColorInterpretation() in _CONTINUOUS_GCI:
        return False
    if band.DataType in (gdal.GDT_Float32, gdal.GDT_Float64):
        return False
    nbits = int(band.GetMetadata("IMAGE_STRUCTURE").get("NBITS", 0))
    if nbits == 1:
        return True
    scale = band.GetScale()
    offset = band.GetOffset()
    if scale not in (None, 1.0) or offset not in (None, 0.0):
        return False
    return _metadata_contains_discrete_hints(band.GetMetadata() or {})


def get_gtiff_predictor_option(band) -> str:
    """Return the safest GeoTIFF predictor option for a GDAL band."""
    if band is None:
        return "PREDICTOR=NO"

    dtype = band.DataType
    if dtype in (gdal.GDT_Float32, gdal.GDT_Float64):
        return "PREDICTOR=3"

    if dtype in INT_DTYPE_VALUES:
        nbits = int(band.GetMetadata("IMAGE_STRUCTURE").get("NBITS", 0))
        if dtype == gdal.GDT_Byte and nbits not in (0, 8):
            return "PREDICTOR=NO"
        return "PREDICTOR=2"

    return "PREDICTOR=NO"


def get_standard_gtiff_creation_options(band) -> list[str]:
    """Return the standard non-COG GeoTIFF creation options used by exports.

    DEFLATE chosen over ZSTD here because exports leave our pipeline and may
    be opened in older QGIS / ArcGIS / non-geo tooling whose libtiff lacks
    ZSTD support (per GDAL GTiff docs and QGIS issue #51244). Internal COG
    storage in convert_to_cog still uses ZSTD — those files only round-trip
    inside our own services.
    """
    return [
        "COMPRESS=DEFLATE",
        "ZLEVEL=6",
        get_gtiff_predictor_option(band),
        "TILED=YES",
        "BIGTIFF=IF_SAFER",
        "NUM_THREADS=ALL_CPUS",
    ]
