from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.constants.formats import FORMAT_REGISTRY, serialize_export_formats
from app.models.exports import ExportStatus
from app.models.files import Asset, AssetStatus
from app.services.exports.service import ExportService


class _NoExistingExportResult:
    def scalar_one_or_none(self):
        return None


class _FakeDb:
    def __init__(self, asset):
        self.asset = asset
        self.added = []
        self.commits = 0

    async def get(self, model, item_id):
        if model is Asset and item_id == self.asset.id:
            return self.asset
        return None

    async def execute(self, stmt):
        return _NoExistingExportResult()

    def add(self, obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid4()
        self.added.append(obj)

    async def commit(self):
        self.commits += 1

    async def refresh(self, obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid4()


@pytest.mark.asyncio
async def test_gdb_vector_child_can_create_export(monkeypatch):
    asset_id = uuid4()
    session_id = uuid4()
    user_id = uuid4()
    dispatched = {}
    asset = SimpleNamespace(
        id=asset_id,
        name="roads",
        kind="vector",
        status=AssetStatus.READY.value,
        asset_role="container_child",
        container_asset_id=uuid4(),
        metadata_={"container_type": "filegdb", "crs": "EPSG:3857"},
        geoparquet_data_parts=[],
        geoparquet=None,
        cog=None,
    )
    db = _FakeDb(asset)

    async def fake_dispatch(**kwargs):
        dispatched.update(kwargs)
        return SimpleNamespace(id=uuid4())

    from app.core.execution import dispatcher

    monkeypatch.setattr(dispatcher.TaskDispatcher, "dispatch", fake_dispatch)

    export = await ExportService().create_export(
        db,
        asset_id=asset_id,
        session_id=session_id,
        user_id=user_id,
        requested_format="geojson",
    )

    assert export.status == ExportStatus.PROCESSING
    assert export.asset_id == asset_id
    assert export.requested_format == "geojson"
    assert export.metadata_["target_crs"] == "EPSG:4326"
    assert dispatched["name"] == "export_asset"
    assert dispatched["args"]["asset_id"] == str(asset_id)
    assert dispatched["args"]["requested_format"] == "geojson"


@pytest.mark.asyncio
async def test_gdb_container_parent_cannot_create_layer_export(monkeypatch):
    asset_id = uuid4()
    asset = SimpleNamespace(
        id=asset_id,
        name="city.gdb",
        kind="other",
        status=AssetStatus.READY.value,
        asset_role="container",
        container_asset_id=None,
        metadata_={"container_type": "filegdb"},
    )
    db = _FakeDb(asset)

    with pytest.raises(ValueError, match="does not support asset kind"):
        await ExportService().create_export(
            db,
            asset_id=asset_id,
            session_id=uuid4(),
            user_id=uuid4(),
            requested_format="geojson",
        )

    assert db.added == []


def test_png_and_jpeg_are_exposed_as_raster_exports_only():
    formats = {item["id"]: item for item in serialize_export_formats()}

    assert formats["png"]["kinds"] == ["raster"]
    assert formats["jpeg"]["kinds"] == ["raster"]
    assert FORMAT_REGISTRY["png"].supports_kind("raster") is True
    assert FORMAT_REGISTRY["png"].supports_kind("vector") is False
    assert FORMAT_REGISTRY["jpeg"].supports_kind("raster") is True
    assert FORMAT_REGISTRY["jpeg"].supports_kind("tabular") is False


@pytest.mark.asyncio
async def test_raster_image_exports_reject_unsafe_source_types():
    asset_id = uuid4()
    asset = SimpleNamespace(
        id=asset_id,
        name="elevation",
        kind="raster",
        status=AssetStatus.READY.value,
        asset_role="container_child",
        metadata_={"container_type": "filegdb", "raster_facts": {"dtype": "Float32", "width": 100, "height": 100}},
        cog=None,
    )
    db = _FakeDb(asset)

    with pytest.raises(ValueError, match="PNG cannot store floating-point data"):
        await ExportService().create_export(
            db,
            asset_id=asset_id,
            session_id=uuid4(),
            user_id=uuid4(),
            requested_format="png",
        )

    with pytest.raises(ValueError, match="JPEG cannot store floating-point data"):
        await ExportService().create_export(
            db,
            asset_id=asset_id,
            session_id=uuid4(),
            user_id=uuid4(),
            requested_format="jpeg",
        )

    assert db.added == []


@pytest.mark.asyncio
async def test_jpeg_export_rejects_oversized_raster_dimension():
    asset_id = uuid4()
    asset = SimpleNamespace(
        id=asset_id,
        name="wide-raster",
        kind="raster",
        status=AssetStatus.READY.value,
        asset_role="container_child",
        metadata_={"container_type": "filegdb", "raster_facts": {"dtype": "Byte", "width": 70000, "height": 100}},
        cog=None,
    )
    db = _FakeDb(asset)

    with pytest.raises(ValueError, match="JPEG export is not supported"):
        await ExportService().create_export(
            db,
            asset_id=asset_id,
            session_id=uuid4(),
            user_id=uuid4(),
            requested_format="jpeg",
        )

    assert db.added == []
