from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.constants.assets import AssetKind
from app.models.files import AssetStatus
from app.services.assets.service import AssetService


class _FakeScalars:
    def __init__(self, *, first_value=None, all_value=None):
        self._first_value = first_value
        self._all_value = all_value if all_value is not None else []

    def first(self):
        return self._first_value

    def all(self):
        return self._all_value


class _FakeResult:
    def __init__(self, *, first_value=None, all_value=None):
        self._scalars = _FakeScalars(first_value=first_value, all_value=all_value)

    def scalars(self):
        return self._scalars


class _FakeDb:
    def __init__(self, asset):
        self.asset = asset
        self.execute_calls = 0
        self.commits = 0

    async def execute(self, _stmt):
        self.execute_calls += 1
        if self.execute_calls == 1:
            return _FakeResult(first_value=self.asset)
        if self.execute_calls == 2:
            return _FakeResult(first_value=None)
        if self.execute_calls == 3:
            return _FakeResult(all_value=[])
        return _FakeResult()

    async def refresh(self, _asset):
        return None

    async def commit(self):
        self.commits += 1


@pytest.mark.asyncio
async def test_dispatch_preprocess_allows_filegdb_child_crs_resume_without_original_file(monkeypatch):
    asset_id = uuid4()
    session_id = uuid4()
    user_id = uuid4()
    primary_file = SimpleNamespace(
        filename="roads_metadata.csv",
        file_format="csv",
        size_bytes=128,
    )
    asset = SimpleNamespace(
        id=asset_id,
        session_id=session_id,
        user_id=user_id,
        kind=AssetKind.VECTOR.value,
        status=AssetStatus.PROCESSING,
        deleted_at=None,
        files=[],
        primary=primary_file,
        asset_role="container_child",
        metadata_={
            "container_type": "filegdb",
            "processing_error_code": "missing_crs",
            "crs_override": "EPSG:4326",
        },
        created_by_task_id=None,
        updated_at=None,
    )
    fake_db = _FakeDb(asset)
    dispatched = {}

    async def fake_dispatch_root_task(**kwargs):
        dispatched.update(kwargs)
        return str(uuid4())

    async def fake_publish_asset_state(_asset):
        return None

    monkeypatch.setattr(
        "app.services.tasks.service.task_service.dispatch_root_task",
        fake_dispatch_root_task,
    )
    monkeypatch.setattr(
        "app.utils.task_messages.publish_asset_state",
        fake_publish_asset_state,
    )

    task_id = await AssetService().dispatch_preprocess_if_needed(fake_db, str(asset_id))

    assert task_id is not None
    assert dispatched["name"] == "preprocess_asset"
    assert dispatched["args"]["asset_id"] == str(asset_id)
    assert dispatched["args"]["filename"] == "roads_metadata.csv"
    assert str(asset.created_by_task_id) == str(task_id)
    assert fake_db.commits == 1
