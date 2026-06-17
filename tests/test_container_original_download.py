from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.api.v1 import files as files_api
from app.models.files import Asset, AssetFile, AssetFileStatus, AssetStatus
from app.services.assets.service import AssetService
from app.services.storage import factory as storage_factory


class _ScalarResult:
    def __init__(self, value=None):
        self.value = value

    def scalar(self):
        return self.value


class _Scalars:
    def __init__(self, values):
        self.values = values

    def all(self):
        return self.values

    def first(self):
        return self.values[0] if self.values else None


class _ScalarsResult:
    def __init__(self, values):
        self.values = values

    def scalars(self):
        return _Scalars(self.values)


class _FakeSessionMaker:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeDatabaseService:
    def __init__(self, db):
        self.db = db

    def get_session_maker(self):
        return _FakeSessionMaker(self.db)


class _DownloadDb:
    def __init__(self, asset):
        self.asset = asset

    async def execute(self, stmt):
        return _ScalarsResult([self.asset])


class _PreserveOriginalsDb:
    def __init__(self, root_asset, originals):
        self.root_asset = root_asset
        self.originals = originals
        self.execute_calls = 0
        self.commits = 0

    async def execute(self, stmt):
        self.execute_calls += 1
        if self.execute_calls == 1:
            return _ScalarResult(uuid4())
        return _ScalarsResult(self.originals)

    async def get(self, model, asset_id):
        return self.root_asset

    async def commit(self):
        self.commits += 1


@pytest.mark.asyncio
async def test_download_filegdb_parent_uses_original_zip(monkeypatch):
    asset_id = uuid4()
    session_id = uuid4()
    user_id = uuid4()
    asset = Asset(
        id=asset_id,
        user_id=user_id,
        session_id=session_id,
        kind="other",
        name="city.gdb",
        status=AssetStatus.READY.value,
        asset_role="container",
        metadata_={"container_type": "filegdb"},
    )
    original = AssetFile(
        id=uuid4(),
        asset_id=asset_id,
        file_format="filegdb",
        purpose="original",
        filename="city.gdb.zip",
        storage_path="sessions/s1/uploads/city.gdb.zip",
        size_bytes=1024,
        status=AssetFileStatus.ACTIVE,
    )
    asset.files = [original]
    seen = {}

    class _Storage:
        async def get_download_url(self, *, bucket, key, filename):
            seen.update({"bucket": bucket, "key": key, "filename": filename})
            return "https://signed.example/city.gdb.zip"

    monkeypatch.setattr(files_api, "verify_token", lambda token: (str(user_id), str(session_id)))
    monkeypatch.setattr(files_api, "db_service", _FakeDatabaseService(_DownloadDb(asset)))
    monkeypatch.setattr(storage_factory, "get_storage_provider", lambda: _Storage())

    response = await files_api.download_file(
        asset_id=asset_id,
        session_id=str(session_id),
        token="token",
    )

    assert response.status_code in {302, 307}
    assert response.headers["location"] == "https://signed.example/city.gdb.zip"
    assert seen["key"] == original.storage_path
    assert seen["filename"] == "city.gdb.zip"


@pytest.mark.asyncio
async def test_consume_and_clear_preserves_original_filegdb_upload():
    root_asset_id = uuid4()
    original = SimpleNamespace(
        file_format="filegdb",
        purpose="original",
        storage_path="sessions/s1/uploads/city.gdb.zip",
        deleted_at=None,
        status=AssetFileStatus.ACTIVE,
    )
    root_asset = SimpleNamespace(
        id=root_asset_id,
        asset_role="container",
        metadata_={"container_type": "filegdb"},
    )
    db = _PreserveOriginalsDb(root_asset, [original])

    purged = await AssetService().consume_and_clear_originals(
        db,
        root_asset_id=root_asset_id,
        task_id=uuid4(),
    )

    assert purged == 0
    assert original.status == AssetFileStatus.ACTIVE
    assert original.deleted_at is None
    assert db.commits == 0
