import stat
import zipfile
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.constants.formats import find_invalid_uploads, resolve_file_groups
from app.core.execution.base import DataValidationError
from app.schemas.files import ContainerManifestResponse
from app.services.gis.containers import secure_zip
from app.services.gis.containers.secure_zip import extract_single_container_dir


def _container_pipeline():
    pytest.importorskip("osgeo", reason="FileGDB container pipeline requires GDAL/osgeo")
    from app.services.gis.containers import pipeline

    return pipeline


def _write_zip(path, entries):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


def _zip_directory(root, archive, base_dir):
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in root.rglob("*"):
            if path.is_file():
                zf.write(path, path.relative_to(base_dir).as_posix())


def _mark_zip_encrypted(path):
    data = bytearray(path.read_bytes())
    local_sig = b"PK\x03\x04"
    central_sig = b"PK\x01\x02"
    local = data.find(local_sig)
    central = data.find(central_sig)
    assert local >= 0
    assert central >= 0
    local_flags = local + 6
    central_flags = central + 8
    data[local_flags : local_flags + 2] = (
        int.from_bytes(data[local_flags : local_flags + 2], "little") | 0x1
    ).to_bytes(2, "little")
    data[central_flags : central_flags + 2] = (
        int.from_bytes(data[central_flags : central_flags + 2], "little") | 0x1
    ).to_bytes(2, "little")
    path.write_bytes(data)


def test_filegdb_zip_is_allowed_only_for_filegdb_ingestion():
    assert find_invalid_uploads(["city.gdb.zip"], ingestion_type="filegdb") == []
    assert find_invalid_uploads(["city.gdb.zip"], ingestion_type="geojson") == ["city.gdb.zip"]
    assert find_invalid_uploads(["city.gdb.zip"], ingestion_type=None) == ["city.gdb.zip"]


def test_zarr_zip_uses_selected_ingestion_type():
    groups = resolve_file_groups(["climate.zarr.zip"], "zarr")
    assert groups[0]["is_complete"] is True
    assert find_invalid_uploads(["climate.zarr.zip"], ingestion_type="zarr") == []


def test_secure_zip_extracts_single_gdb_root(tmp_path):
    archive = tmp_path / "valid.zip"
    _write_zip(
        archive,
        {
            "demo.gdb/a00000001.gdbtable": b"table",
            "demo.gdb/a00000001.gdbtablx": b"index",
        },
    )

    extracted = extract_single_container_dir(archive, tmp_path / "out", required_suffix=".gdb")

    assert extracted.root_path.name == "demo.gdb"
    assert (extracted.root_path / "a00000001.gdbtable").read_bytes() == b"table"


def test_secure_zip_extracts_single_zarr_root(tmp_path):
    archive = tmp_path / "valid_zarr.zip"
    _write_zip(
        archive,
        {
            "climate.zarr/.zgroup": b"{}",
            "climate.zarr/temp/.zarray": b"{}",
        },
    )

    extracted = extract_single_container_dir(archive, tmp_path / "out", required_suffix=".zarr")

    assert extracted.root_path.name == "climate.zarr"
    assert (extracted.root_path / ".zgroup").read_bytes() == b"{}"


def test_secure_zip_allows_tiny_highly_compressed_gdb_members(tmp_path):
    archive = tmp_path / "tiny_compressed.zip"
    _write_zip(
        archive,
        {
            "demo.gdb/a00000001.gdbtable": b"0" * 4096,
            "demo.gdb/a00000001.gdbtablx": b"0" * 4096,
        },
    )

    extracted = extract_single_container_dir(archive, tmp_path / "out", required_suffix=".gdb")

    assert extracted.root_path.name == "demo.gdb"


def test_secure_zip_rejects_multiple_container_roots(tmp_path):
    archive = tmp_path / "two_roots.zip"
    _write_zip(
        archive,
        {
            "demo.gdb/a00000001.gdbtable": b"table",
            "other.gdb/a00000001.gdbtable": b"table",
        },
    )

    with pytest.raises(DataValidationError):
        extract_single_container_dir(archive, tmp_path / "out", required_suffix=".gdb")


def test_secure_zip_rejects_files_outside_container_root(tmp_path):
    archive = tmp_path / "outside_root.zip"
    _write_zip(
        archive,
        {
            "demo.gdb/a00000001.gdbtable": b"table",
            "readme.txt": b"outside",
        },
    )

    with pytest.raises(DataValidationError):
        extract_single_container_dir(archive, tmp_path / "out", required_suffix=".gdb")


def test_secure_zip_rejects_gdb_file_without_directory_contents(tmp_path):
    archive = tmp_path / "fake.zip"
    _write_zip(archive, {"demo.gdb": b"not a directory"})

    with pytest.raises(DataValidationError):
        extract_single_container_dir(archive, tmp_path / "out", required_suffix=".gdb")


def test_secure_zip_rejects_encrypted_entries(tmp_path):
    archive = tmp_path / "encrypted.zip"
    _write_zip(archive, {"demo.gdb/a00000001.gdbtable": b"table"})
    _mark_zip_encrypted(archive)

    with pytest.raises(DataValidationError):
        extract_single_container_dir(archive, tmp_path / "out", required_suffix=".gdb")


def test_secure_zip_rejects_too_many_entries(tmp_path, monkeypatch):
    archive = tmp_path / "too_many.zip"
    _write_zip(
        archive,
        {
            "demo.gdb/a00000001.gdbtable": b"table",
            "demo.gdb/a00000001.gdbtablx": b"index",
        },
    )
    monkeypatch.setattr(secure_zip, "MAX_ZIP_ENTRIES", 1)

    with pytest.raises(DataValidationError):
        extract_single_container_dir(archive, tmp_path / "out", required_suffix=".gdb")


def test_secure_zip_rejects_uncompressed_size_limit(tmp_path, monkeypatch):
    archive = tmp_path / "too_large.zip"
    _write_zip(archive, {"demo.gdb/a00000001.gdbtable": b"table"})
    monkeypatch.setattr(secure_zip, "MAX_ZIP_UNCOMPRESSED_BYTES", 3)

    with pytest.raises(DataValidationError):
        extract_single_container_dir(archive, tmp_path / "out", required_suffix=".gdb")


def test_secure_zip_rejects_high_compression_ratio(tmp_path, monkeypatch):
    archive = tmp_path / "ratio.zip"
    _write_zip(archive, {"demo.gdb/a00000001.gdbtable": b"0" * 4096})
    monkeypatch.setattr(secure_zip, "MIN_ZIP_RATIO_CHECK_BYTES", 1)
    monkeypatch.setattr(secure_zip, "MAX_ZIP_COMPRESSION_RATIO", 2.0)

    with pytest.raises(DataValidationError):
        extract_single_container_dir(archive, tmp_path / "out", required_suffix=".gdb")


@pytest.mark.parametrize(
    "member",
    [
        "../escape.gdb/a00000001.gdbtable",
        "/absolute.gdb/a00000001.gdbtable",
        "demo.gdb/inner.zip",
        "demo.gdb/run.ps1",
    ],
)
def test_secure_zip_rejects_unsafe_members(tmp_path, member):
    archive = tmp_path / "unsafe.zip"
    _write_zip(archive, {member: b"bad"})

    with pytest.raises(DataValidationError):
        extract_single_container_dir(archive, tmp_path / "out", required_suffix=".gdb")


def test_secure_zip_rejects_symlink_entries(tmp_path):
    archive = tmp_path / "symlink.zip"
    info = zipfile.ZipInfo("demo.gdb/link")
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(info, "target")

    with pytest.raises(DataValidationError):
        extract_single_container_dir(archive, tmp_path / "out", required_suffix=".gdb")


def test_filegdb_zip_preprocesses_vector_feature_dataset_and_table(tmp_path, monkeypatch):
    pipeline = _container_pipeline()
    ogr = pytest.importorskip("osgeo.ogr", reason="FileGDB integration requires GDAL/OGR")
    osr = pytest.importorskip("osgeo.osr", reason="FileGDB integration requires GDAL/OSR")
    driver = ogr.GetDriverByName("OpenFileGDB")
    if driver is None or driver.GetMetadataItem("DCAP_CREATE") != "YES":
        pytest.skip("OpenFileGDB create support is not available")

    try:
        from app.services.gis.vector import pipeline as vector_pipeline

        monkeypatch.setattr(vector_pipeline.settings.vector_tiles, "duckdb_enabled", False, raising=False)
        monkeypatch.setattr(vector_pipeline.settings.vector_tiles, "dual_write", False, raising=False)
        monkeypatch.setattr(vector_pipeline.settings.vector_tiles, "pmtiles_enabled", False, raising=False)
    except Exception:
        pass

    source_dir = tmp_path / "source"
    source_dir.mkdir()
    gdb_path = source_dir / "sample.gdb"
    dataset = driver.CreateDataSource(str(gdb_path))
    if dataset is None:
        pytest.skip("OpenFileGDB data source creation failed")

    srs = osr.SpatialReference()
    srs.ImportFromEPSG(4326)

    def add_spatial_layer(name, geom_type, wkt, options=None):
        layer = dataset.CreateLayer(name, srs, geom_type, options or [])
        assert layer is not None
        layer.CreateField(ogr.FieldDefn("name", ogr.OFTString))
        feature = ogr.Feature(layer.GetLayerDefn())
        feature.SetField("name", name)
        feature.SetGeometry(ogr.CreateGeometryFromWkt(wkt))
        assert layer.CreateFeature(feature) == 0

    add_spatial_layer("cities", ogr.wkbPoint, "POINT (31.2357 30.0444)")
    add_spatial_layer(
        "roads",
        ogr.wkbLineString,
        "LINESTRING (31.20 30.00, 31.30 30.10)",
        ["FEATURE_DATASET=Transport"],
    )
    table = dataset.CreateLayer("lookup_codes", None, ogr.wkbNone)
    assert table is not None
    table.CreateField(ogr.FieldDefn("code", ogr.OFTString))
    feature = ogr.Feature(table.GetLayerDefn())
    feature.SetField("code", "A")
    assert table.CreateFeature(feature) == 0
    dataset = None

    archive = tmp_path / "sample.gdb.zip"
    _zip_directory(gdb_path, archive, source_dir)

    result = pipeline.preprocess_container_asset(
        file_path=archive,
        optimized_dir=tmp_path / "optimized",
        parent_asset_id="00000000-0000-0000-0000-000000000001",
        parent_name="sample.gdb.zip",
        container_type="filegdb",
    )

    manifest = result.parent_metadata["container_manifest"]
    ready_data = [
        item for item in manifest
        if item.get("processing_status") == "ready"
        and item.get("processing_capability") in {"map", "table"}
    ]
    assert result.parent_metadata["container_usable_child_count"] == 3
    assert result.parent_metadata["container_failed_child_count"] == 0
    assert result.parent_metadata["vector_layer_count"] == 2
    assert result.parent_metadata["table_layer_count"] == 1
    assert len(ready_data) == 3
    assert any(item.get("source_layer_name") == "roads" and item.get("source_group_path") == "Transport" for item in manifest)
    assert any(
        artifact.get("kind") == "vector" and artifact.get("file_format") == "geoparquet"
        for artifact in result.artifacts
    )
    assert any(
        artifact.get("kind") == "tabular" and artifact.get("file_format") == "parquet"
        for artifact in result.artifacts
    )


def test_filegdb_vector_child_missing_crs_requires_action(tmp_path):
    pipeline = _container_pipeline()
    artifacts, item = pipeline._process_vector_child(
        container_path=tmp_path / "demo.gdb",
        layer={
            "name": "roads",
            "source_layer_name": "roads",
            "geometry_types": ["LineString"],
            "is_spatial": True,
            "processing_status": "discovered",
        },
        work_dir=tmp_path,
        parent_asset_id="00000000-0000-0000-0000-000000000001",
        source_container_type="filegdb",
    )

    assert item["processing_status"] == "action_required"
    assert item["processing_error_code"] == "missing_crs"
    assert artifacts[0]["asset_status"] == "action_required"
    assert artifacts[0]["kind"] == "vector"
    assert artifacts[0]["blocking_issues"][0]["code"] == "missing_crs"


def test_filegdb_vector_child_mixed_geometry_is_metadata_only(tmp_path):
    pipeline = _container_pipeline()
    artifacts, item = pipeline._process_vector_child(
        container_path=tmp_path / "demo.gdb",
        layer={
            "name": "mixed",
            "source_layer_name": "mixed",
            "geometry_types": ["Point", "Polygon"],
            "original_geometry_types": ["Point", "Polygon"],
            "geometry_family": "unknown_or_mixed",
            "crs": "EPSG:4326",
            "is_spatial": True,
            "processing_status": "discovered",
        },
        work_dir=tmp_path,
        parent_asset_id="00000000-0000-0000-0000-000000000001",
        source_container_type="filegdb",
    )

    assert item["processing_capability"] == "metadata_only"
    assert item["processing_status"] == "metadata_only"
    assert item["processing_error_code"] == "unsupported_mixed_geometry"
    assert item["geometry_family"] == "unknown_or_mixed"
    assert item["original_geometry_types"] == ["Point", "Polygon"]
    assert artifacts[0]["kind"] == "vector"
    assert artifacts[0]["asset_metadata"]["map_disabled_reason"] == "unsupported_mixed_geometry"


def test_geometry_family_metadata_groups_single_families():
    pipeline = _container_pipeline()

    assert pipeline._geometry_family_metadata(["Point", "MultiPoint"])["geometry_family"] == "point_family"
    assert pipeline._geometry_family_metadata(["LineString", "MultiLineString"])["geometry_family"] == "line_family"
    assert pipeline._geometry_family_metadata(["Polygon", "MultiPolygon"])["geometry_family"] == "polygon_family"
    assert pipeline._geometry_family_metadata(["Point", "Polygon"])["geometry_family"] == "unknown_or_mixed"


def test_geometry_family_metadata_normalizes_gdal_3d_names():
    pipeline = _container_pipeline()

    assert pipeline._geometry_family_metadata(["Point Z"])["geometry_family"] == "point_family"
    assert pipeline._geometry_family_metadata(["3D Multi Point"])["geometry_family"] == "point_family"
    assert pipeline._geometry_family_metadata(["3D Multi Line String"])["geometry_family"] == "line_family"
    assert pipeline._geometry_family_metadata(["3D Multi Polygon"])["geometry_family"] == "polygon_family"


def test_empty_feature_class_error_is_explicit():
    pipeline = _container_pipeline()

    exc = DataValidationError("roads contains 0 spatial features. Empty vector datasets cannot be optimized or tiled.")

    assert pipeline._vector_child_error_code(exc) == "empty_feature_class"
    assert "empty" in pipeline._vector_child_user_message("empty_feature_class", exc).lower()


def test_filegdb_subtypes_parse_from_feature_class_definition():
    pipeline = _container_pipeline()

    definition = """
    <DEFeatureClassInfo xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
      <Name>Roads</Name>
      <SubtypeFieldName>RoadType1</SubtypeFieldName>
      <DefaultSubtypeCode>1</DefaultSubtypeCode>
      <Subtypes>
        <Subtype><SubtypeName>Highway</SubtypeName><SubtypeCode>1</SubtypeCode></Subtype>
        <Subtype><SubtypeName>Primary</SubtypeName><SubtypeCode>2</SubtypeCode></Subtype>
        <Subtype><SubtypeName>Local Road</SubtypeName><SubtypeCode>3</SubtypeCode></Subtype>
      </Subtypes>
    </DEFeatureClassInfo>
    """

    parsed = pipeline._parse_filegdb_subtype_definition(definition)

    assert parsed["field_name"] == "RoadType1"
    assert parsed["default_code"] == 1
    assert parsed["subtypes"] == [
        {"code": 1, "name": "Highway"},
        {"code": 2, "name": "Primary"},
        {"code": 3, "name": "Local Road"},
    ]


def test_filegdb_subtypes_match_catalog_item_by_uuid():
    pipeline = _container_pipeline()
    catalog_item = {"uuid": "{abc}", "name": "Roads", "physical_name": "ROADS"}
    subtypes = [{
        "name": "Roads subtypes",
        "source_uuid": "{abc}",
        "source_layer_name": "Roads",
        "field_name": "RoadType1",
        "subtypes": [{"code": 1, "name": "Highway"}],
        "type_name": "Subtype",
    }]

    matches = pipeline._domain_or_subtype_matches(catalog_item, subtypes)

    assert matches == [{
        "name": "Roads subtypes",
        "type_name": "Subtype",
        "source_layer_name": "Roads",
        "field_name": "RoadType1",
        "subtypes": [{"code": 1, "name": "Highway"}],
    }]


def test_filegdb_coded_value_domain_parser_includes_values_and_source():
    pipeline = _container_pipeline()

    definition = """
    <GPCodedValueDomain2>
      <DomainName>Road Status</DomainName>
      <FieldType>esriFieldTypeSmallInteger</FieldType>
      <Description>Road Status</Description>
      <CodedValues>
        <CodedValue><Name>Active</Name><Code>1</Code></CodedValue>
        <CodedValue><Name>Inactive</Name><Code>2</Code></CodedValue>
      </CodedValues>
    </GPCodedValueDomain2>
    """

    parsed = pipeline._parse_filegdb_domain_definition(definition)

    assert parsed["name"] == "Road Status"
    assert parsed["type"] == "coded_value"
    assert parsed["esri_type"] == "esriFieldTypeSmallInteger"
    assert parsed["values"] == [{"code": 1, "name": "Active"}, {"code": 2, "name": "Inactive"}]


def test_filegdb_range_domain_parser_includes_min_max():
    pipeline = _container_pipeline()

    definition = """
    <GPRangeDomain2>
      <DomainName>Speed Range</DomainName>
      <FieldType>esriFieldTypeInteger</FieldType>
      <MinValue>0</MinValue>
      <MaxValue>100</MaxValue>
    </GPRangeDomain2>
    """

    parsed = pipeline._parse_filegdb_domain_definition(definition)

    assert parsed["name"] == "Speed Range"
    assert parsed["type"] == "range"
    assert parsed["min"] == 0
    assert parsed["max"] == 100


def test_filegdb_field_domain_binding_and_field_enrichment():
    pipeline = _container_pipeline()
    domains = [{
        "id": "{domain-id}",
        "name": "Road Status",
        "type": "coded_value",
        "esri_type": "esriFieldTypeSmallInteger",
        "source": "gdb_xml",
        "usage": "used",
        "values": [{"code": 1, "name": "Active"}],
    }]
    bindings = [{
        "field_name": "status",
        "domain_id": "{domain-id}",
        "domain_name": "Road Status",
        "valid": True,
    }]
    fields = pipeline._enrich_schema_fields_with_domains(
        [{"name": "status", "type": "INTEGER"}],
        bindings,
        domains,
    )

    assert fields[0]["type"] == "integer"
    assert fields[0]["domain"]["applied"] is True
    assert fields[0]["domain"]["valid"] is True
    assert fields[0]["domain"]["values"] == [{"code": 1, "name": "Active"}]


def test_filegdb_missing_domain_binding_is_invalid_not_fatal():
    pipeline = _container_pipeline()

    fields = pipeline._enrich_schema_fields_with_domains(
        [{"name": "status", "type": "INTEGER"}],
        [{"field_name": "status", "domain_name": "Missing", "valid": False, "reason": "missing_domain_definition"}],
        [],
    )

    assert fields[0]["domain"]["valid"] is False
    assert fields[0]["domain"]["reason"] == "missing_domain_definition"


def test_filegdb_domain_usage_marks_used_and_unused():
    pipeline = _container_pipeline()
    domains = [
        {"id": "{used}", "name": "Used", "usage": "unused"},
        {"id": "{unused}", "name": "Unused", "usage": "unused"},
    ]

    marked = pipeline._mark_domain_usage(
        domains,
        [{"domain_id": "{used}", "domain_name": "Used", "valid": True}],
        [],
    )

    assert marked[0]["usage"] == "used"
    assert marked[1]["usage"] == "unused"


def test_filegdb_subtype_domain_override_is_enriched_with_domain():
    pipeline = _container_pipeline()
    subtypes = [{
        "name": "Roads subtypes",
        "subtypes": [{
            "code": 1,
            "name": "Highway",
            "field_values": [{"field_name": "status", "domain_name": "Road Status"}],
        }],
    }]
    domains = [{
        "id": "{domain-id}",
        "name": "Road Status",
        "type": "coded_value",
        "source": "gdb_xml",
        "values": [{"code": 1, "name": "Active"}],
    }]

    enriched = pipeline._enrich_subtype_domain_overrides(subtypes, domains)

    override = enriched[0]["subtype_field_domains"][0]
    assert override["precedence"] == "subtype_domain"
    assert override["domain"]["applied"] is True
    assert override["domain"]["values"] == [{"code": 1, "name": "Active"}]


def test_container_raster_child_missing_crs_requires_action(tmp_path, monkeypatch):
    pipeline = _container_pipeline()

    def raise_missing_crs(**kwargs):
        raise DataValidationError(
            "This file has no coordinate reference system (CRS). Assign a CRS before continuing."
        )

    monkeypatch.setattr(pipeline, "preprocess_raster_asset", raise_missing_crs)

    artifacts, item = pipeline._process_raster_child(
        source_path=tmp_path / "demo.gdb",
        subdataset_name="OpenFileGDB:demo.gdb:raster",
        source_name="raster",
        work_dir=tmp_path,
        parent_asset_id="00000000-0000-0000-0000-000000000001",
        source_container_type="filegdb",
        source_metadata={
            "source_subdataset_name": "OpenFileGDB:demo.gdb:raster",
            "gdb_item_type": "raster_dataset",
        },
    )

    assert item["processing_status"] == "action_required"
    assert item["processing_error_code"] == "missing_crs"
    assert artifacts[0]["asset_status"] == "action_required"
    assert artifacts[0]["kind"] == "raster"
    assert artifacts[0]["blocking_issues"][0]["code"] == "missing_crs"


def test_discover_raster_sources_handles_direct_filegdb_raster(tmp_path, monkeypatch):
    pipeline = _container_pipeline()

    class FakeDriver:
        ShortName = "OpenFileGDB"

    class FakeBand:
        DataType = pipeline.gdal.GDT_UInt16

    class FakeDataset:
        RasterCount = 7
        RasterXSize = 7701
        RasterYSize = 7841

        def GetSubDatasets(self):
            return []

        def GetMetadata(self):
            return {"RASTER_DATASET": "emm"}

        def GetDriver(self):
            return FakeDriver()

        def GetDescription(self):
            return "/tmp/demo.gdb"

        def GetProjectionRef(self):
            return "EPSG:4326"

        def GetGeoTransform(self):
            return (0.0, 0.001, 0.0, 1.0, 0.0, -0.001)

        def GetRasterBand(self, _index):
            return FakeBand()

    monkeypatch.setattr(pipeline.gdal, "OpenEx", lambda *_args, **_kwargs: FakeDataset())

    sources = pipeline._discover_raster_sources(tmp_path / "demo.gdb")

    assert sources == [
        {
            "name": "emm",
            "description": "/tmp/demo.gdb",
            "subdataset_name": None,
            "gdb_item_type": "raster_dataset",
            "processing_status": "discovered",
            "band_count": 7,
            "width": 7701,
            "height": 7841,
            "driver": "OpenFileGDB",
            "crs": "EPSG:4326",
            "raw_crs": "EPSG:4326",
            "geo_transform": [0.0, 0.001, 0.0, 1.0, 0.0, -0.001],
            "bounds": [0.0, -6.841, 7.701, 1.0],
            "bounds_wgs84": [0.0, -6.841, 7.701, 1.0],
            "dtype": "UInt16",
        }
    ]


def test_filegdb_raster_child_reprocess_uses_parent_zip_and_assigned_crs(tmp_path, monkeypatch):
    pipeline = _container_pipeline()
    archive = tmp_path / "demo.zip"
    _write_zip(
        archive,
        {
            "demo.gdb/a00000001.gdbtable": b"table",
            "demo.gdb/a00000001.gdbtablx": b"index",
        },
    )
    captured = {}

    def fake_process_raster_child(**kwargs):
        captured.update(kwargs)
        return (
            [{"asset_id": kwargs["child_id"], "name": kwargs["source_name"]}],
            {
                "asset_id": kwargs["child_id"],
                "source_subdataset_name": kwargs["subdataset_name"],
                "processing_capability": "map",
                "processing_status": "ready",
            },
        )

    monkeypatch.setattr(pipeline, "_process_raster_child", fake_process_raster_child)

    result = pipeline.preprocess_filegdb_child_asset(
        parent_zip_path=archive,
        optimized_dir=tmp_path / "optimized",
        parent_asset_id="parent-1",
        child_asset_id="child-1",
        child_name="raster",
        child_metadata={
            "source_display_name": "raster",
            "source_subdataset_name": "OpenFileGDB:demo.gdb:raster",
            "gdb_item_type": "raster_dataset",
            "processing_error_code": "missing_crs",
        },
        source_crs_override="EPSG:4326",
    )

    assert captured["child_id"] == "child-1"
    assert captured["source_crs_override"] == "EPSG:4326"
    assert captured["subdataset_name"] == "OpenFileGDB:demo.gdb:raster"
    assert result.parent_metadata["container_manifest"][0]["processing_status"] == "ready"


def test_container_raster_child_manifest_includes_converted_metadata(tmp_path, monkeypatch):
    pipeline = _container_pipeline()
    out_path = tmp_path / "raster.tif"
    out_path.write_bytes(b"tif")
    captured = {}

    def fake_preprocess_raster_asset(**kwargs):
        captured.update(kwargs)
        asset_metadata = {
            "raster_facts": {
                "crs": "EPSG:4326",
                "width": 8,
                "height": 8,
                "bands_count": 1,
            },
            "bounds_wgs84": [31.0, 29.92, 31.08, 30.0],
        }
        return SimpleNamespace(
            artifact=SimpleNamespace(asset_metadata=asset_metadata),
            artifacts=[
                {
                    "path": str(out_path),
                    "asset_id": kwargs["root_asset_id"],
                    "name": kwargs["asset_name"],
                    "file_format": "cog",
                    "purpose": "data",
                    "asset_metadata": asset_metadata,
                }
            ],
        )

    monkeypatch.setattr(pipeline, "preprocess_raster_asset", fake_preprocess_raster_asset)

    artifacts, item = pipeline._process_raster_child(
        source_path=tmp_path / "sample.nc",
        subdataset_name=None,
        source_name="sample",
        work_dir=tmp_path,
        parent_asset_id="00000000-0000-0000-0000-000000000001",
        source_container_type="netcdf",
        source_metadata={"band_count": 1},
    )

    assert item["processing_status"] == "ready"
    assert item["raster_facts"]["crs"] == "EPSG:4326"
    assert item["bounds_wgs84"] == [31.0, 29.92, 31.08, 30.0]
    assert captured["cleanup_source"] is False
    assert captured["output_stem"] == "sample"
    assert artifacts[0]["asset_metadata"]["container_type"] == "netcdf"
    assert artifacts[0]["asset_metadata"]["raster_facts"]["width"] == 8


def test_netcdf_and_zarr_containers_preprocess_to_cog_when_gdal_drivers_available(tmp_path):
    pipeline = _container_pipeline()
    gdal = pytest.importorskip("osgeo.gdal", reason="Raster container integration requires GDAL")
    osr = pytest.importorskip("osgeo.osr", reason="Raster container integration requires GDAL/OSR")

    required_drivers = {
        "GTiff": gdal.GetDriverByName("GTiff"),
        "netCDF": gdal.GetDriverByName("netCDF"),
        "Zarr": gdal.GetDriverByName("Zarr"),
    }
    if any(driver is None for driver in required_drivers.values()):
        pytest.skip("Required raster container GDAL drivers are not available")
    if required_drivers["netCDF"].GetMetadataItem("DCAP_CREATECOPY") != "YES":
        pytest.skip("netCDF CreateCopy support is not available")
    if required_drivers["Zarr"].GetMetadataItem("DCAP_CREATE") != "YES":
        pytest.skip("Zarr Create support is not available")

    source_tif = tmp_path / "source.tif"
    source = required_drivers["GTiff"].Create(str(source_tif), 8, 8, 1, gdal.GDT_Byte)
    assert source is not None
    source.SetGeoTransform((31.0, 0.01, 0, 30.0, 0, -0.01))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(4326)
    source.SetProjection(srs.ExportToWkt())
    source.GetRasterBand(1).Fill(7)
    source = None

    netcdf_path = tmp_path / "sample.nc"
    source = gdal.Open(str(source_tif))
    netcdf = required_drivers["netCDF"].CreateCopy(str(netcdf_path), source)
    if netcdf is None:
        pytest.skip("netCDF sample creation failed")
    netcdf = None
    source = None

    zarr_dir = tmp_path / "sample.zarr"
    zarr = required_drivers["Zarr"].Create(str(zarr_dir), 8, 8, 1, gdal.GDT_Byte)
    if zarr is None:
        pytest.skip("Zarr sample creation failed")
    zarr.SetGeoTransform((31.0, 0.01, 0, 30.0, 0, -0.01))
    zarr.SetProjection(srs.ExportToWkt())
    zarr = None
    zarr_zip = tmp_path / "sample.zarr.zip"
    _zip_directory(zarr_dir, zarr_zip, tmp_path)

    cases = [
        ("netcdf", netcdf_path),
        ("zarr", zarr_zip),
    ]
    for index, (container_type, path) in enumerate(cases, start=1):
        result = pipeline.preprocess_container_asset(
            file_path=path,
            optimized_dir=tmp_path / f"optimized_{container_type}",
            parent_asset_id=f"00000000-0000-0000-0000-00000000000{index}",
            parent_name=path.name,
            container_type=container_type,
        )

        manifest = result.parent_metadata["container_manifest"]
        assert result.parent_metadata["container_usable_child_count"] == 1
        assert result.parent_metadata["container_failed_child_count"] == 0
        assert manifest[0]["processing_status"] == "ready"
        assert manifest[0]["processing_capability"] == "map"
        assert manifest[0]["raster_facts"]["crs"] == "EPSG:4326"
        assert any(
            artifact.get("kind") == "raster" and artifact.get("file_format") == "cog"
            for artifact in result.artifacts
        )


def test_filegdb_preprocess_rejects_fake_gdb_even_with_embedded_data(tmp_path, monkeypatch):
    pipeline = _container_pipeline()
    archive = tmp_path / "fake.gdb.zip"
    _write_zip(
        archive,
        {
            "fake.gdb/embedded.tif": b"not a real geodatabase",
        },
    )

    monkeypatch.setattr(pipeline, "_discover_filegdb_layers", lambda _path: [])
    monkeypatch.setattr(pipeline, "_extract_filegdb_metadata", lambda _path: {})
    monkeypatch.setattr(pipeline, "_discover_raster_sources", lambda _path: [])

    with pytest.raises(DataValidationError, match="readable File Geodatabase"):
        pipeline.preprocess_container_asset(
            file_path=archive,
            optimized_dir=tmp_path / "optimized",
            parent_asset_id="00000000-0000-0000-0000-000000000001",
            parent_name="fake.gdb.zip",
            container_type="filegdb",
        )


def test_filegdb_preprocess_ignores_loose_files_inside_gdb(tmp_path, monkeypatch):
    pipeline = _container_pipeline()
    archive = tmp_path / "demo.gdb.zip"
    _write_zip(
        archive,
        {
            "demo.gdb/a00000001.gdbtable": b"table",
            "demo.gdb/a00000001.gdbtablx": b"index",
            "demo.gdb/loose_roads.shp": b"not a shapefile",
            "demo.gdb/loose_roads.shx": b"not a shapefile index",
            "demo.gdb/loose_roads.dbf": b"not a table",
            "demo.gdb/loose_raster.tif": b"not a raster",
        },
    )

    monkeypatch.setattr(
        pipeline,
        "_discover_filegdb_layers",
        lambda _path: [
            {
                "name": "real_feature_class",
                "source_layer_name": "real_feature_class",
                "is_spatial": True,
                "geometry_types": ["Point"],
                "processing_status": "discovered",
            }
        ],
    )
    monkeypatch.setattr(pipeline, "_extract_filegdb_metadata", lambda _path: {})
    monkeypatch.setattr(pipeline, "_discover_raster_sources", lambda _path: [])
    result = pipeline.preprocess_container_asset(
        file_path=archive,
        optimized_dir=tmp_path / "optimized",
        parent_asset_id="00000000-0000-0000-0000-000000000001",
        parent_name="demo.gdb.zip",
        container_type="filegdb",
    )

    manifest_names = {item.get("source_layer_name") for item in result.parent_metadata["container_manifest"]}
    ignored_paths = {item.get("path") for item in result.parent_metadata["ignored_package_files"]}
    assert manifest_names == {"real_feature_class"}
    assert result.parent_metadata["embedded_vector_layer_count"] == 0
    assert result.parent_metadata["embedded_raster_layer_count"] == 0
    assert result.parent_metadata["ignored_package_file_count"] == 4
    assert {
        "loose_roads.shp",
        "loose_roads.shx",
        "loose_roads.dbf",
        "loose_raster.tif",
    }.issubset(ignored_paths)


def test_filegdb_discovery_marks_raster_internal_tables_metadata_only(monkeypatch, tmp_path):
    pipeline = _container_pipeline()

    def fake_discover(_path, *, driver_name, open_options):
        if open_options:
            return []
        return [
            {
                "name": "roads",
                "source_layer_name": "roads",
                "is_spatial": True,
                "geometry_types": ["LineString"],
                "processing_status": "discovered",
            },
            {
                "name": "fras_blk_imagery",
                "source_layer_name": "fras_blk_imagery",
                "is_spatial": False,
                "gdb_item_type": "table",
                "processing_status": "discovered",
            },
        ]

    monkeypatch.setattr(pipeline, "_discover_ogr_layers_with_gdal", fake_discover)

    layers = pipeline._discover_filegdb_layers(tmp_path / "demo.gdb")
    raster_internal = next(layer for layer in layers if layer["name"] == "fras_blk_imagery")
    roads = next(layer for layer in layers if layer["name"] == "roads")

    assert roads.get("processing_capability") != "metadata_only"
    assert raster_internal["gdb_item_type"] == "raster_internal_table"
    assert raster_internal["processing_capability"] == "metadata_only"
    assert raster_internal["processing_error_code"] == "filegdb_internal_raster_table"


def test_filegdb_catalog_metadata_enriches_layers_and_surfaces_unreadable_objects():
    pipeline = _container_pipeline()
    filegdb_metadata = {
        "items": [
            {
                "uuid": "layer-1",
                "name": "roads",
                "physical_name": "roads",
                "path": "\\Transport\\roads",
                "group_path": "Transport",
                "type_name": "Feature Class",
                "definition": "uses RoadDomain",
            },
            {
                "uuid": "mosaic-1",
                "name": "Imagery",
                "physical_name": "Imagery",
                "path": "\\Imagery",
                "type_name": "Mosaic Dataset",
            },
            {
                "uuid": "annotation-1",
                "name": "RoadLabels",
                "physical_name": "RoadLabels",
                "path": "\\Transport\\RoadLabels",
                "type_name": "Annotation Feature Class",
            },
            {
                "uuid": "network-1",
                "name": "StreetNetwork",
                "physical_name": "StreetNetwork",
                "path": "\\Transport\\StreetNetwork",
                "type_name": "Network Dataset",
            },
            {
                "uuid": "domain-1",
                "name": "RoadDomain",
                "path": "\\RoadDomain",
                "type_name": "Coded Value Domain",
            },
        ],
        "relationships": [
            {
                "origin_id": "layer-1",
                "origin_name": "roads",
                "destination_id": "attachments-1",
                "destination_name": "roads__ATTACH",
                "type_name": "Attachment Relationship",
            }
        ],
        "domains": [{"name": "RoadDomain", "type_name": "Coded Value Domain"}],
        "subtypes": [],
        "attachments": [{"attachment_table_name": "roads__ATTACH"}],
    }

    enriched = pipeline._apply_filegdb_catalog_metadata(
        [{"name": "roads", "source_layer_name": "roads", "is_spatial": True}],
        filegdb_metadata,
    )
    metadata_only = pipeline._catalog_metadata_only_layers(enriched, filegdb_metadata)

    assert enriched[0]["source_group_path"] == "Transport"
    assert enriched[0]["has_attachments"] is True
    assert enriched[0]["attachment_table_name"] == "roads__ATTACH"
    assert enriched[0]["filegdb_relationships"][0]["destination_name"] == "roads__ATTACH"
    assert enriched[0]["filegdb_domains"][0]["name"] == "RoadDomain"
    assert metadata_only[0]["name"] == "Imagery"
    assert metadata_only[0]["processing_error_code"] == "unsupported_gdb_raster"
    by_name = {item["name"]: item for item in metadata_only}
    assert by_name["RoadLabels"]["gdb_item_type"] == "annotation"
    assert by_name["RoadLabels"]["processing_error_code"] == "unsupported_gdb_object"
    assert by_name["StreetNetwork"]["gdb_item_type"] == "network_dataset"
    assert by_name["StreetNetwork"]["processing_error_code"] == "unsupported_gdb_object"


def test_filegdb_attachment_tables_are_metadata_only_children():
    pipeline = _container_pipeline()
    filegdb_metadata = {
        "items": [
            {
                "uuid": "attach-1",
                "name": "roads__ATTACH",
                "physical_name": "roads__ATTACH",
                "path": "\\Transport\\roads__ATTACH",
                "type_name": "Attachment Table",
            }
        ],
        "relationships": [],
        "domains": [],
        "subtypes": [],
        "attachments": [{"attachment_table_name": "roads__ATTACH"}],
    }

    enriched = pipeline._apply_filegdb_catalog_metadata(
        [{"name": "roads__ATTACH", "source_layer_name": "roads__ATTACH", "is_spatial": False}],
        filegdb_metadata,
    )

    assert enriched[0]["gdb_item_type"] == "attachment_table"
    assert enriched[0]["processing_capability"] == "metadata_only"
    assert enriched[0]["processing_error_code"] == "filegdb_attachment_metadata"


def test_filegdb_attachment_child_publishes_downloadable_zip(tmp_path, monkeypatch):
    pipeline = _container_pipeline()
    zip_path = tmp_path / "attachments.zip"
    zip_path.write_bytes(b"PK\x05\x06" + b"\0" * 18)

    monkeypatch.setattr(
        pipeline,
        "_extract_filegdb_attachment_package",
        lambda **kwargs: {
            "zip_path": zip_path,
            "attachment_count": 1,
            "attachments": [{"filename": "photo.jpg", "size_bytes": 10}],
        },
    )

    artifacts, item = pipeline._process_metadata_child(
        layer={
            "name": "roads__ATTACH",
            "source_layer_name": "roads__ATTACH",
            "gdb_item_type": "attachment_table",
            "processing_capability": "metadata_only",
            "processing_status": "metadata_only",
            "processing_error_code": "filegdb_attachment_metadata",
        },
        container_path=tmp_path / "demo.gdb",
        work_dir=tmp_path / "work",
        parent_asset_id="00000000-0000-0000-0000-000000000001",
        source_container_type="filegdb",
    )

    assert item["attachment_count"] == 1
    assert item["attachment_download_available"] is True
    assert artifacts[0]["file_format"] == "zip"
    assert artifacts[0]["purpose"] == "data"
    assert artifacts[1]["file_format"] == "csv"
    assert artifacts[1]["purpose"] == "metadata"


def test_filegdb_catalog_raster_placeholder_removed_when_gdal_reads_raster(tmp_path):
    pipeline = _container_pipeline()
    metadata_layers = [
        {
            "name": "Imagery",
            "source_display_name": "Imagery",
            "gdb_item_type": "unsupported_raster_dataset",
            "processing_capability": "metadata_only",
            "processing_status": "metadata_only",
            "processing_error_code": "unsupported_gdb_raster",
        },
        {
            "name": "Network",
            "source_display_name": "Network",
            "gdb_item_type": "unsupported_gdb_object",
            "processing_capability": "metadata_only",
            "processing_status": "metadata_only",
            "processing_error_code": "unsupported_gdb_object",
        },
    ]

    filtered = pipeline._filter_catalog_metadata_replaced_by_rasters(
        metadata_layers,
        [{"name": "Imagery", "gdb_item_type": "raster_dataset"}],
    )

    assert [item["name"] for item in filtered] == ["Network"]


def test_filegdb_hierarchy_groups_include_children_and_type_counts():
    pipeline = _container_pipeline()
    groups = pipeline._catalog_hierarchy_groups([
        {
            "name": "roads",
            "physical_name": "roads",
            "path": "\\Transport\\roads",
            "group_path": "Transport",
            "type_name": "Feature Class",
        },
        {
            "name": "stops",
            "physical_name": "stops",
            "path": "\\Transport\\stops",
            "group_path": "Transport",
            "type_name": "Table",
        },
    ])

    assert groups == [
        {
            "path": "Transport",
            "name": "Transport",
            "child_count": 2,
            "children": [
                {
                    "name": "roads",
                    "physical_name": "roads",
                    "type_name": "Feature Class",
                    "path": "\\Transport\\roads",
                },
                {
                    "name": "stops",
                    "physical_name": "stops",
                    "type_name": "Table",
                    "path": "\\Transport\\stops",
                },
            ],
            "type_counts": {"Feature Class": 1, "Table": 1},
        }
    ]


def test_filegdb_raster_support_summarizes_runtime_readiness_and_unsupported_catalog_items():
    pipeline = _container_pipeline()
    support = pipeline._summarize_filegdb_raster_support(
        manifest=[
            {
                "source_kind": "raster",
                "source_display_name": "Imagery",
                "source_subdataset_name": "OpenFileGDB:demo.gdb:Imagery",
                "gdb_item_type": "raster_dataset",
                "processing_capability": "map",
                "processing_status": "ready",
                "driver": "OpenFileGDB",
                "band_count": 3,
                "width": 512,
                "height": 256,
                "dtype": "Byte",
                "crs": "EPSG:3857",
            }
        ],
        raster_sources=[],
        catalog_metadata_layers=[
            {
                "name": "Mosaic",
                "gdb_item_type": "unsupported_raster_dataset",
                "processing_capability": "metadata_only",
                "processing_status": "metadata_only",
                "processing_error_code": "unsupported_gdb_raster",
            }
        ],
    )

    by_name = {item["name"]: item for item in support}
    assert by_name["Imagery"]["can_map"] is True
    assert by_name["Imagery"]["readable_by_runtime"] is True
    assert by_name["Imagery"]["width"] == 512
    assert by_name["Mosaic"]["can_map"] is False
    assert by_name["Mosaic"]["readable_by_runtime"] is False
    assert by_name["Mosaic"]["processing_error_code"] == "unsupported_gdb_raster"


def test_filegdb_system_table_reader_falls_back_to_ogr(monkeypatch, tmp_path):
    pipeline = _container_pipeline()
    captured = {}

    def raise_pyogrio(*args, **kwargs):
        raise RuntimeError("hidden system table")

    class FakeFieldDefn:
        def __init__(self, name):
            self._name = name

        def GetName(self):
            return self._name

    class FakeLayerDefn:
        def __init__(self, fields):
            self._fields = fields

        def GetFieldCount(self):
            return len(self._fields)

        def GetFieldDefn(self, index):
            return FakeFieldDefn(self._fields[index])

    class FakeFeature:
        def __init__(self, values):
            self._values = values

        def GetField(self, name):
            return self._values.get(name)

    class FakeLayer:
        def __init__(self):
            self._features = [
                FakeFeature({"UUID": "layer-1", "Name": "roads"}),
                FakeFeature({"UUID": "layer-2", "Name": "buildings"}),
            ]

        def GetLayerDefn(self):
            return FakeLayerDefn(["UUID", "Name"])

        def ResetReading(self):
            return None

        def __iter__(self):
            return iter(self._features)

    class FakeDataset:
        def GetLayerByName(self, layer_name):
            assert layer_name == "GDB_Items"
            return FakeLayer()

    def fake_open_ex(path, mode, allowed_drivers=None, open_options=None):
        captured["allowed_drivers"] = allowed_drivers
        captured["open_options"] = open_options
        return FakeDataset()

    monkeypatch.setattr(pipeline.pyogrio, "read_dataframe", raise_pyogrio)
    monkeypatch.setattr(pipeline.gdal, "OpenEx", fake_open_ex)

    records = pipeline._read_filegdb_table_records(
        tmp_path / "sample.gdb",
        "GDB_Items",
        max_features=1,
    )

    assert captured["allowed_drivers"] == [pipeline.FILEGDB_DRIVER]
    assert pipeline.FILEGDB_LIST_ALL_TABLES_OPTION in captured["open_options"]
    assert records == [{"UUID": "layer-1", "Name": "roads"}]


def test_container_parent_metadata_counts_action_required_children():
    pipeline = _container_pipeline()
    metadata = pipeline._build_parent_metadata(
        container_type="filegdb",
        source_filename="demo.gdb.zip",
        manifest=[
            {"processing_capability": "map", "processing_status": "ready"},
            {"processing_capability": "map", "processing_status": "action_required"},
            {"processing_capability": "metadata_only", "processing_status": "metadata_only"},
            {"processing_capability": "metadata_only", "processing_status": "failed"},
        ],
    )

    assert metadata["container_usable_child_count"] == 1
    assert metadata["container_action_required_child_count"] == 1
    assert metadata["container_metadata_only_count"] == 2
    assert metadata["container_failed_child_count"] == 1
    assert metadata["container_processing_status"] == "ready_with_children"
    assert metadata["container_vector_child_count"] == 0


def test_container_parent_metadata_exposes_warnings():
    pipeline = _container_pipeline()
    metadata = pipeline._build_parent_metadata(
        container_type="filegdb",
        source_filename="demo.gdb.zip",
        manifest=[
            {
                "source_layer_name": "mixed",
                "processing_capability": "metadata_only",
                "processing_status": "metadata_only",
                "processing_error_code": "unsupported_mixed_geometry",
            },
        ],
        extra={
            "container_warnings": pipeline._container_warnings(
                manifest=[
                    {
                        "source_layer_name": "mixed",
                        "processing_capability": "metadata_only",
                        "processing_status": "metadata_only",
                        "processing_error_code": "unsupported_mixed_geometry",
                    },
                ],
                ignored_package_files=[{"path": "loose.shp"}],
            )
        },
    )

    codes = {warning["code"] for warning in metadata["container_warnings"]}
    assert "ignored_loose_filegdb_package_files" in codes
    assert "unsupported_mixed_geometry_children" in codes


def test_container_parent_metadata_counts_children_by_kind():
    pipeline = _container_pipeline()
    metadata = pipeline._build_parent_metadata(
        container_type="filegdb",
        source_filename="demo.gdb.zip",
        manifest=[
            {"source_kind": "vector", "gdb_item_type": "feature_class", "processing_capability": "map", "processing_status": "ready"},
            {"source_kind": "raster", "gdb_item_type": "raster_dataset", "processing_capability": "map", "processing_status": "ready"},
            {"source_kind": "table", "gdb_item_type": "table", "processing_capability": "table", "processing_status": "ready"},
            {"gdb_item_type": "network_dataset", "processing_capability": "metadata_only", "processing_status": "metadata_only", "processing_error_code": "unsupported_gdb_object"},
        ],
    )

    assert metadata["container_vector_child_count"] == 1
    assert metadata["container_raster_child_count"] == 1
    assert metadata["container_table_child_count"] == 1
    assert metadata["container_advanced_metadata_count"] == 1


def test_container_manifest_response_exposes_gdb_metadata_sections():
    response = ContainerManifestResponse(
        asset_id=uuid4(),
        container_type="filegdb",
        spatial_refs=[{"name": "WGS 84", "auth_name": "EPSG", "auth_srid": 4326}],
        internal_system_tables=[
            {
                "source_layer_name": "GDB_Items",
                "gdb_item_type": "system_table",
                "processing_status": "metadata_only",
            }
        ],
        domains=[{"name": "RoadDomain"}],
        relationships=[{"name": "RoadAttachments"}],
        attachments=[{"attachment_table_name": "roads__ATTACH"}],
        vector_child_count=2,
        raster_child_count=1,
        table_child_count=1,
        advanced_metadata_count=3,
        runtime_capabilities={"driver": "OpenFileGDB", "raster_read": True},
        rebuild_support={"supported_child_kinds": ["vector", "tabular"]},
    )

    payload = response.model_dump()

    assert payload["spatial_refs"][0]["auth_srid"] == 4326
    assert payload["internal_system_tables"][0]["source_layer_name"] == "GDB_Items"
    assert payload["domains"][0]["name"] == "RoadDomain"
    assert payload["relationships"][0]["name"] == "RoadAttachments"
    assert payload["attachments"][0]["attachment_table_name"] == "roads__ATTACH"
    assert payload["vector_child_count"] == 2
    assert payload["raster_child_count"] == 1
    assert payload["runtime_capabilities"]["raster_read"] is True
    assert payload["rebuild_support"]["supported_child_kinds"] == ["vector", "tabular"]


def test_filegdb_rebuild_support_preserves_original_package_objects():
    pipeline = _container_pipeline()
    support = pipeline._filegdb_rebuild_support_metadata()

    assert support["preserves_original_system_tables"] is True
    assert support["preserves_raster_datasets"] is True
    assert support["preserves_advanced_objects"] is True
    assert support["applies_raster_child_updates"] is False


def test_container_child_reprocess_updates_parent_manifest_counts():
    pipeline = _container_pipeline()
    parent_metadata = pipeline._build_parent_metadata(
        container_type="filegdb",
        source_filename="demo.gdb.zip",
        manifest=[
            {
                "asset_id": "child-1",
                "source_layer_name": "roads",
                "processing_capability": "map",
                "processing_status": "action_required",
            },
            {
                "asset_id": "child-2",
                "source_layer_name": "buildings",
                "processing_capability": "map",
                "processing_status": "ready",
            },
        ],
    )

    patch = pipeline.merge_container_child_manifest_item(
        parent_metadata,
        {
            "asset_id": "child-1",
            "source_layer_name": "roads",
            "processing_capability": "map",
            "processing_status": "ready",
        },
    )

    assert patch["container_usable_child_count"] == 2
    assert patch["container_action_required_child_count"] == 0
    assert patch["container_manifest"][0]["processing_status"] == "ready"
