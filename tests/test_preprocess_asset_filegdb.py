from pathlib import Path
from types import SimpleNamespace

from app.constants.assets import AssetKind
from app.core.gis import tasks


def test_preprocess_asset_routes_filegdb_container_when_kind_is_other(monkeypatch):
    asset = SimpleNamespace(
        status="processing",
        kind=AssetKind.OTHER,
        name="demo.gdb",
        metadata={"container_type": "filegdb"},
        files=[],
        local_path=lambda: Path("/tmp/demo.zip"),
    )
    calls: dict[str, object] = {}

    monkeypatch.setattr(tasks, "resolve_asset", lambda _asset_id: asset)
    monkeypatch.setattr(tasks, "get_current_workspace", lambda _session_id: Path("/tmp/work"))
    monkeypatch.setattr(tasks, "_download_uploaded_sidecars", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tasks.context, "report_progress", lambda *_args, **_kwargs: None)

    def fake_preprocess_container_asset(**kwargs):
        calls.update(kwargs)
        return SimpleNamespace(artifacts=[{"asset_metadata": {"asset_role": "container_child"}}])

    monkeypatch.setattr(tasks, "preprocess_container_asset", fake_preprocess_container_asset)
    monkeypatch.setattr(
        tasks,
        "preprocess_vector_asset",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("vector path should not run")),
    )
    monkeypatch.setattr(
        tasks,
        "preprocess_raster_asset",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("raster path should not run")),
    )

    result = tasks.preprocess_asset("session-1", "demo.gdb.zip", "asset-1")

    assert result.status == "SUCCESS"
    assert len(result.artifacts) == 1
    assert calls["container_type"] == "filegdb"
    assert calls["parent_asset_id"] == "asset-1"
    assert calls["parent_name"] == "demo.gdb"
