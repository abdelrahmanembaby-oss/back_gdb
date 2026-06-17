from pathlib import Path

import pytest

from app.constants.formats import FORMAT_REGISTRY


def _require_gdal_driver(driver_name: str):
    gdal = pytest.importorskip("osgeo.gdal", reason="GDAL is required for export integration tests")
    if gdal.GetDriverByName(driver_name) is None:
        pytest.skip(f"GDAL driver {driver_name!r} is not available")
    return gdal


def test_container_vector_child_exports_to_user_formats(tmp_path):
    _require_gdal_driver("GeoJSON")
    _require_gdal_driver("ESRI Shapefile")
    _require_gdal_driver("KML")
    gpd = pytest.importorskip("geopandas", reason="GeoPandas is required to build GeoParquet sample")
    shapely_geometry = pytest.importorskip("shapely.geometry")

    from app.services.gis.vector.export import export_vector_to_format

    source_path = tmp_path / "roads.parquet"
    gdf = gpd.GeoDataFrame(
        {
            "name": ["road-1"],
            "geometry": [shapely_geometry.LineString([(31.0, 30.0), (31.1, 30.1)])],
        },
        crs="EPSG:4326",
    )
    gdf.to_parquet(source_path)

    geojson_files = export_vector_to_format(
        source_path=source_path,
        output_dir=tmp_path / "geojson",
        asset_name="roads",
        format_config=FORMAT_REGISTRY["geojson"],
        target_crs="EPSG:4326",
    )
    assert [path.suffix.lower() for path in geojson_files] == [".geojson"]
    assert geojson_files[0].read_text(encoding="utf-8").strip().startswith("{")

    shapefile_files = export_vector_to_format(
        source_path=source_path,
        output_dir=tmp_path / "shapefile",
        asset_name="roads",
        format_config=FORMAT_REGISTRY["shapefile"],
    )
    shapefile_exts = {path.suffix.lower() for path in shapefile_files}
    assert {".shp", ".shx", ".dbf"}.issubset(shapefile_exts)

    kml_files = export_vector_to_format(
        source_path=source_path,
        output_dir=tmp_path / "kml",
        asset_name="roads",
        format_config=FORMAT_REGISTRY["kml"],
        target_crs="EPSG:4326",
    )
    assert [path.suffix.lower() for path in kml_files] == [".kml"]
    assert "<kml" in kml_files[0].read_text(encoding="utf-8", errors="ignore")


def test_container_raster_child_exports_to_user_formats(tmp_path):
    gdal = _require_gdal_driver("GTiff")
    _require_gdal_driver("PNG")
    _require_gdal_driver("JPEG")
    osr = pytest.importorskip("osgeo.osr", reason="OSR is required to build raster sample")

    from app.services.gis.raster.export import export_raster_to_format

    source_path = tmp_path / "source.tif"
    source = gdal.GetDriverByName("GTiff").Create(str(source_path), 8, 8, 1, gdal.GDT_Byte)
    assert source is not None
    source.SetGeoTransform((31.0, 0.01, 0, 30.0, 0, -0.01))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(4326)
    source.SetProjection(srs.ExportToWkt())
    source.GetRasterBand(1).Fill(7)
    source = None

    geotiff_files = export_raster_to_format(
        cog_path=source_path,
        output_path=tmp_path / "export.tif",
        format_config=FORMAT_REGISTRY["geotiff"],
    )
    assert [path.suffix.lower() for path in geotiff_files] == [".tif"]
    assert geotiff_files[0].stat().st_size > 0

    png_files = export_raster_to_format(
        cog_path=source_path,
        output_path=tmp_path / "export.png",
        format_config=FORMAT_REGISTRY["png"],
    )
    png_exts = {path.suffix.lower() for path in png_files}
    assert ".png" in png_exts
    assert png_exts.intersection({".pgw", ".pngw", ".wld"})

    jpeg_files = export_raster_to_format(
        cog_path=source_path,
        output_path=tmp_path / "export.jpg",
        format_config=FORMAT_REGISTRY["jpeg"],
    )
    jpeg_exts = {path.suffix.lower() for path in jpeg_files}
    assert ".jpg" in jpeg_exts
    assert jpeg_exts.intersection({".jgw", ".jpgw", ".jpegw", ".wld"})
