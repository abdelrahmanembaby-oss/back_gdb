from app.services.gis.vector.delta_layer import (
    apply_schema_overlay_to_schema,
    build_delta_overlay_sql,
    build_schema_projection_sql,
    empty_schema_overlay,
    ensure_delta_layer_metadata,
    merge_schema_overlay,
    normalize_delta_layer_metadata,
    validate_delta_layer_metadata,
)


def test_normalize_delta_layer_metadata_fills_contract_defaults():
    delta = normalize_delta_layer_metadata({"enabled": True, "paths": {"updates": "u.parquet"}})

    assert delta["format"] == "griidai-vector-delta-v1"
    assert delta["enabled"] is True
    assert delta["fid_column"] == "griidai_fid"
    assert delta["paths"]["updates"] == "u.parquet"
    assert "inserts" in delta["paths"]
    assert "byte_size" in delta["stats"]
    assert validate_delta_layer_metadata(delta) == []


def test_ensure_delta_layer_metadata_preserves_existing_runtime_context():
    metadata = {
        "tile_runtime": {
            "layout": "single_runtime_ready_parquet",
            "tile_version": 7,
            "schema_version": 3,
        },
        "tile_zoom_policy": {"profile": "roads"},
    }

    repaired = ensure_delta_layer_metadata(metadata)

    assert repaired["tile_runtime"]["layout"] == "single_runtime_ready_parquet"
    assert repaired["tile_runtime"]["tile_version"] == 7
    assert repaired["tile_runtime"]["schema_version"] == 3
    assert repaired["tile_zoom_policy"] == {"profile": "roads"}
    assert repaired["delta_layer"]["format"] == "griidai-vector-delta-v1"
    assert repaired["tile_runtime"]["delta_layer"]["format"] == "griidai-vector-delta-v1"


def test_manifest_delta_layer_repair_adds_missing_contract_to_vector_asset():
    try:
        from uuid import uuid4

        from app.models.files import Asset
        from app.services.assets.manifest import _ensure_vector_delta_layer_metadata
    except ModuleNotFoundError as exc:
        if exc.name in {"bcrypt", "dotenv", "pydantic"}:
            return
        raise

    asset = Asset(
        id=uuid4(),
        user_id=uuid4(),
        session_id=uuid4(),
        kind="vector",
        name="legacy-vector",
        status="ready",
        metadata_={
            "tile_runtime": {
                "layout": "single_runtime_ready_parquet",
                "tile_version": 5,
            },
            "tile_zoom_policy": {"profile": "generic_vector"},
        },
    )

    _ensure_vector_delta_layer_metadata(asset)

    assert asset.metadata_["tile_runtime"]["layout"] == "single_runtime_ready_parquet"
    assert asset.metadata_["tile_runtime"]["tile_version"] == 5
    assert asset.metadata_["tile_zoom_policy"] == {"profile": "generic_vector"}
    assert asset.metadata_["delta_layer"]["format"] == "griidai-vector-delta-v1"
    assert asset.metadata_["tile_runtime"]["delta_layer"]["format"] == "griidai-vector-delta-v1"


def test_storage_guard_blocks_existing_vector_parquet_replacement():
    try:
        from app.core.config import settings
        from app.sdk.storage import Storage
    except ModuleNotFoundError as exc:
        if exc.name in {"dotenv", "pydantic", "sqlalchemy"}:
            return
        raise

    storage = Storage()
    storage._get_runtime_context = lambda: ("11111111-1111-1111-1111-111111111111", None)
    storage._get_asset_runtime_record = lambda session_id, handle: {
        "asset_id": handle,
        "kind": "vector",
        "file_format": "geoparquet",
    }
    old_enabled = settings.vector_tiles.delta_layer_enabled
    settings.vector_tiles.delta_layer_enabled = True
    try:
        for file_format in ("geoparquet", "parquet"):
            try:
                storage._guard_existing_vector_replacement(
                    asset_id="33333333-3333-3333-3333-333333333333",
                    file_format=file_format,
                    purpose="data",
                )
            except RuntimeError as exc:
                assert "storage.edit_layer" in str(exc)
            else:
                raise AssertionError(f"{file_format} replacement should be blocked")

        storage._guard_existing_vector_replacement(
            asset_id="33333333-3333-3333-3333-333333333333",
            file_format="csv",
            purpose="data",
        )

        storage._guard_existing_vector_replacement(
            asset_id="33333333-3333-3333-3333-333333333333",
            file_format="geoparquet",
            purpose="data",
            file_metadata={
                "engine": "duckdb",
                "partition_role": "canonical_data_part",
                "tile_storage_layout": "canonical_partitioned_geoparquet",
                "runtime_path_id": "low_intro:0",
            },
        )

        storage._guard_existing_vector_replacement(
            asset_id="33333333-3333-3333-3333-333333333333",
            file_format="geoparquet",
            purpose="data",
            file_metadata={
                "engine": "duckdb",
                "tile_storage_layout": "single_runtime_ready_parquet",
                "runtime_path_id": "canonical",
                "tile_version": 1,
                "layer_name": "Metro_Lines",
            },
        )

        storage._guard_existing_vector_replacement(
            asset_id="33333333-3333-3333-3333-333333333333",
            file_format="geoparquet",
            purpose="data",
            file_metadata={
                "engine": "duckdb",
                "tile_storage_layout": "single_runtime_ready_parquet",
                "partition_role": "canonical_data_source",
                "runtime_path_id": "canonical",
                "tile_version": 1,
                "layer_name": "Metro_Entrances",
            },
        )
    finally:
        settings.vector_tiles.delta_layer_enabled = old_enabled


def test_artifact_validator_accepts_tile_runtime_index():
    try:
        from app.core.execution.utils import _validate_artifact_spec
    except ModuleNotFoundError as exc:
        if exc.name in {"dotenv", "pydantic", "sqlalchemy"}:
            return
        raise

    spec = _validate_artifact_spec(
        None,
        "row_group_index",
        {
            "path": "/tmp/row_group_index.parquet",
            "purpose": "tile_runtime_index",
            "file_format": "parquet",
        },
    )

    assert spec["purpose"] == "tile_runtime_index"
    assert spec["file_format"] == "parquet"


def test_duckdb_tile_attribute_projection_uses_delta_schema_overlay():
    try:
        from app.services.gis.duckdb_tiles import _attribute_projection_sql
    except ModuleNotFoundError as exc:
        if exc.name in {"dotenv", "pydantic", "redis", "sqlalchemy"}:
            return
        raise

    metadata = {
        "tile_runtime": {
            "runtime_schema": [
                {"name": "griidai_fid", "type": "VARCHAR"},
                {"name": "NAME", "type": "VARCHAR"},
                {"name": "speed", "type": "DOUBLE"},
                {"name": "geometry", "type": "GEOMETRY"},
            ],
            "attribute_columns": ["label", "score", "speed"],
            "delta_layer": {
                "enabled": True,
                "schema_overlay": {
                    "renames": {"NAME": "label"},
                    "added_columns": [{"name": "score", "type": "DOUBLE", "default": 0}],
                },
            },
        },
    }

    projection = _attribute_projection_sql(metadata)

    assert 'AS "label"' in projection
    assert 'AS "score"' in projection
    assert 'AS "speed"' in projection
    assert 'AS "NAME"' not in projection


def test_schema_projection_applies_rename_hide_and_added_defaults():
    overlay = merge_schema_overlay(
        empty_schema_overlay(),
        renames={"NAME": "display_name"},
        hidden_columns=["internal_note"],
        added_columns=[{"name": "score", "type": "DOUBLE", "default": 0}],
        updated_at="2026-06-07T00:00:00Z",
    )
    delta = normalize_delta_layer_metadata({"enabled": True, "schema_overlay": overlay})
    schema = [
        {"name": "NAME", "type": "VARCHAR"},
        {"name": "internal_note", "type": "VARCHAR"},
        {"name": "height", "type": "DOUBLE"},
    ]

    projection = build_schema_projection_sql(
        schema=schema,
        delta_layer=delta,
        available_columns={"NAME", "internal_note", "height"},
    )

    assert '"NAME" AS "display_name"' in projection
    assert '"height" AS "height"' in projection
    assert 'CAST(0 AS DOUBLE) AS "score"' in projection
    assert "internal_note" not in projection


def test_chained_schema_renames_keep_physical_source_mapping():
    base_schema = [{"name": "NAME", "type": "VARCHAR"}]
    first_overlay = merge_schema_overlay(
        empty_schema_overlay(),
        renames={"NAME": "embaby"},
        updated_at="2026-06-07T00:00:00Z",
    )
    first_delta = normalize_delta_layer_metadata({"enabled": True, "schema_overlay": first_overlay})
    first_schema = apply_schema_overlay_to_schema(base_schema, first_delta)

    second_overlay = merge_schema_overlay(
        first_overlay,
        renames={"embaby": "body"},
        updated_at="2026-06-07T00:01:00Z",
    )
    second_delta = normalize_delta_layer_metadata({"enabled": True, "schema_overlay": second_overlay})
    second_schema = apply_schema_overlay_to_schema(first_schema, second_delta)

    assert first_schema == [{"name": "embaby", "type": "VARCHAR", "source_name": "NAME"}]
    assert second_schema == [{"name": "body", "type": "VARCHAR", "source_name": "NAME"}]


def test_insert_rows_maps_visible_renamed_columns_to_physical_sources():
    try:
        from app.services.gis.vector.edit_layer import _normalize_insert_rows
    except ModuleNotFoundError as exc:
        if exc.name in {"sqlalchemy", "dotenv", "pydantic"}:
            return
        raise

    overlay = merge_schema_overlay(
        empty_schema_overlay(),
        renames={"Shape_Leng": "emno_long"},
        updated_at="2026-06-07T00:00:00Z",
    )
    delta = normalize_delta_layer_metadata({"enabled": True, "schema_overlay": overlay})
    metadata = {
        "schema": [
            {"name": "griidai_fid", "type": "VARCHAR"},
            {"name": "Shape_Leng", "type": "DOUBLE"},
            {"name": "NAME", "type": "VARCHAR"},
            {"name": "geometry", "type": "GEOMETRY"},
        ]
    }

    rows = _normalize_insert_rows(
        [
            {
                "fid": "new-1",
                "emno_long": 123.45,
                "properties": {"NAME": "inserted"},
                "geometry_wkt": "POINT (0 0)",
            }
        ],
        fid_col="griidai_fid",
        metadata=metadata,
        delta_layer=delta,
    )

    assert rows[0]["griidai_fid"] == "new-1"
    assert rows[0]["Shape_Leng"] == 123.45
    assert rows[0]["NAME"] == "inserted"
    assert rows[0]["wkt"] == "POINT (0 0)"
    assert "emno_long" not in rows[0]


def test_update_rows_maps_visible_renamed_columns_to_physical_sources():
    try:
        from app.services.gis.vector.edit_layer import _normalize_row_updates
    except ModuleNotFoundError as exc:
        if exc.name in {"sqlalchemy", "dotenv", "pydantic"}:
            return
        raise

    overlay = merge_schema_overlay(
        empty_schema_overlay(),
        renames={"Shape_Leng": "emno_long"},
        updated_at="2026-06-07T00:00:00Z",
    )
    delta = normalize_delta_layer_metadata({"enabled": True, "schema_overlay": overlay})
    metadata = {
        "schema": [
            {"name": "griidai_fid", "type": "VARCHAR"},
            {"name": "Shape_Leng", "type": "DOUBLE"},
            {"name": "NAME", "type": "VARCHAR"},
            {"name": "geometry", "type": "GEOMETRY"},
        ]
    }

    updates = _normalize_row_updates(
        [{"fid": "row-1", "values": {"emno_long": 987.65}}],
        fid_col="griidai_fid",
        metadata=metadata,
        delta_layer=delta,
    )

    assert updates == {"row-1": {"Shape_Leng": 987.65}}


def test_delta_overlay_sql_adds_default_columns_and_sidecars():
    overlay = merge_schema_overlay(
        empty_schema_overlay(),
        added_columns=[{"name": "review_status", "type": "VARCHAR", "default": "new"}],
        updated_at="2026-06-07T00:00:00Z",
    )
    delta = normalize_delta_layer_metadata(
        {
            "enabled": True,
            "schema_overlay": overlay,
            "paths": {
                "updates": ["sessions/s/assets/a/delta_layer/updates_000001.parquet"],
                "deletes": "sessions/s/assets/a/delta_layer/deletes_000002.parquet",
                "inserts": "gs://bucket/sessions/s/assets/a/delta_layer/inserts_000003.parquet",
            },
        }
    )

    sql = build_delta_overlay_sql(
        base_sql="SELECT * FROM base_table",
        delta_layer=delta,
        bucket="bucket",
        sql_literal=lambda value: value.replace("'", "''"),
    )

    assert 'CAST(\'new\' AS VARCHAR) AS "review_status"' in sql
    assert "read_parquet('gs://bucket/sessions/s/assets/a/delta_layer/updates_000001.parquet')" in sql
    assert "read_parquet('gs://bucket/sessions/s/assets/a/delta_layer/deletes_000002.parquet')" in sql
    assert "read_parquet('gs://bucket/sessions/s/assets/a/delta_layer/inserts_000003.parquet')" in sql
    assert "UNION ALL BY NAME" in sql


def test_delta_overlay_sql_normalizes_geometry_crs_before_union():
    delta = normalize_delta_layer_metadata(
        {
            "enabled": True,
            "paths": {
                "inserts": "sessions/s/assets/a/delta_layer/inserts_000001.parquet",
            },
        }
    )

    sql = build_delta_overlay_sql(
        base_sql="SELECT * FROM base_table",
        delta_layer=delta,
        bucket="bucket",
        sql_literal=lambda value: value.replace("'", "''"),
        geometry_column="geometry",
        geometry_crs="OGC:CRS84",
    )

    assert 'st_setcrs("geometry", \'OGC:CRS84\') AS "geometry"' in sql
    assert 'SELECT * EXCLUDE ("geometry")' in sql


def test_duckdb_tile_delta_sidecar_can_bypass_base_bbox_pruning():
    try:
        from types import SimpleNamespace

        from app.services.gis.duckdb_tiles import (
            _delta_layer_has_row_sidecars,
            _select_runtime_storage_paths,
        )
    except ModuleNotFoundError as exc:
        if exc.name in {"dotenv", "pydantic", "sqlalchemy"}:
            return
        raise

    asset = SimpleNamespace(
        metadata_={
            "bounds_wgs84": [10.0, 10.0, 11.0, 11.0],
            "tile_runtime": {
                "layout": "single_runtime_ready_parquet",
                "delta_layer": {
                    "enabled": True,
                    "paths": {"inserts": ["sessions/s/assets/a/delta_layer/inserts_000001.parquet"]},
                },
            },
        },
        geoparquet=SimpleNamespace(storage_path="sessions/s/assets/a/runtime.parquet"),
    )

    pruned_paths, _, _, candidate_count, _ = _select_runtime_storage_paths(
        asset,
        10,
        tile_bbox=(0.0, 0.0, 1.0, 1.0),
    )
    fallback_paths, _, _, _, _ = _select_runtime_storage_paths(asset, 10, tile_bbox=None)

    assert _delta_layer_has_row_sidecars(asset.metadata_) is True
    assert candidate_count == 1
    assert pruned_paths == []
    assert fallback_paths == ["sessions/s/assets/a/runtime.parquet"]


def test_delta_overlay_sql_executes_against_local_parquet_sidecars():
    try:
        import duckdb
    except ModuleNotFoundError:
        return

    import tempfile
    from pathlib import Path

    overlay = merge_schema_overlay(
        empty_schema_overlay(),
        renames={"NAME": "label"},
        hidden_columns=["value"],
        added_columns=[{"name": "review_status", "type": "VARCHAR", "default": "new"}],
        updated_at="2026-06-07T00:00:00Z",
    )

    with tempfile.TemporaryDirectory(prefix="griidai-delta-test-") as temp_dir:
        root = Path(temp_dir)
        base_path = root / "base.parquet"
        updates_path = root / "updates.parquet"
        deletes_path = root / "deletes.parquet"
        inserts_path = root / "inserts.parquet"

        con = duckdb.connect()
        con.execute(
            """
            COPY (
                SELECT * FROM (
                    VALUES
                    ('1', 'alpha', 10),
                    ('2', 'beta', 20),
                    ('3', 'gamma', 30)
                ) AS t(griidai_fid, NAME, value)
            ) TO ? (FORMAT PARQUET)
            """,
            [str(base_path)],
        )
        con.execute(
            """
            COPY (
                SELECT * FROM (
                    VALUES ('2', 'beta-updated', 25, 'done', 1)
                ) AS t(griidai_fid, NAME, value, review_status, _griidai_edit_seq)
            ) TO ? (FORMAT PARQUET)
            """,
            [str(updates_path)],
        )
        con.execute(
            """
            COPY (
                SELECT * FROM (
                    VALUES ('3', 2)
                ) AS t(griidai_fid, _griidai_edit_seq)
            ) TO ? (FORMAT PARQUET)
            """,
            [str(deletes_path)],
        )
        con.execute(
            """
            COPY (
                SELECT * FROM (
                    VALUES ('4', 'delta', 40, 'inserted', 3)
                ) AS t(griidai_fid, NAME, value, review_status, _griidai_edit_seq)
            ) TO ? (FORMAT PARQUET)
            """,
            [str(inserts_path)],
        )

        delta = normalize_delta_layer_metadata(
            {
                "enabled": True,
                "schema_overlay": overlay,
                "paths": {
                    "updates": [str(updates_path)],
                    "deletes": [str(deletes_path)],
                    "inserts": [str(inserts_path)],
                },
            }
        )
        base_sql = f"SELECT * FROM read_parquet('{str(base_path).replace(chr(39), chr(39) + chr(39))}')"
        overlay_sql = build_delta_overlay_sql(
            base_sql=base_sql,
            delta_layer=delta,
            bucket="unused",
            sql_literal=lambda value: value.replace("'", "''"),
        )
        available_columns = {
            str(row[0])
            for row in con.execute(f"DESCRIBE SELECT * FROM ({overlay_sql})").fetchall()
        }
        projection = build_schema_projection_sql(
            schema=[
                {"name": "griidai_fid", "type": "VARCHAR"},
                {"name": "NAME", "type": "VARCHAR"},
                {"name": "value", "type": "INTEGER"},
            ],
            delta_layer=delta,
            available_columns=available_columns,
        )
        rows = con.execute(
            f"""
            SELECT {projection}
            FROM ({overlay_sql})
            ORDER BY griidai_fid
            """
        ).fetchall()
        columns = [desc[0] for desc in con.description]

    assert columns == ["griidai_fid", "label", "review_status"]
    assert rows == [
        ("1", "alpha", "new"),
        ("2", "beta-updated", "done"),
        ("4", "delta", "inserted"),
    ]


def test_delta_overlay_latest_edit_wins_and_delete_removes_feature():
    try:
        import duckdb
    except ModuleNotFoundError:
        return

    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory(prefix="griidai-delta-latest-test-") as temp_dir:
        root = Path(temp_dir)
        base_path = root / "base.parquet"
        first_update_path = root / "updates_1.parquet"
        second_update_path = root / "updates_2.parquet"
        deletes_path = root / "deletes.parquet"

        con = duckdb.connect()
        con.execute(
            """
            COPY (
                SELECT * FROM (
                    VALUES
                    ('1', 'alpha', 'new'),
                    ('2', 'beta', 'new'),
                    ('3', 'gamma', 'new')
                ) AS t(griidai_fid, NAME, status)
            ) TO ? (FORMAT PARQUET)
            """,
            [str(base_path)],
        )
        con.execute(
            """
            COPY (
                SELECT * FROM (
                    VALUES ('2', 'beta-reviewed', 'reviewed', 1)
                ) AS t(griidai_fid, NAME, status, _griidai_edit_seq)
            ) TO ? (FORMAT PARQUET)
            """,
            [str(first_update_path)],
        )
        con.execute(
            """
            COPY (
                SELECT * FROM (
                    VALUES ('2', 'beta-approved', 'approved', 3)
                ) AS t(griidai_fid, NAME, status, _griidai_edit_seq)
            ) TO ? (FORMAT PARQUET)
            """,
            [str(second_update_path)],
        )
        con.execute(
            """
            COPY (
                SELECT * FROM (
                    VALUES ('3', 4)
                ) AS t(griidai_fid, _griidai_edit_seq)
            ) TO ? (FORMAT PARQUET)
            """,
            [str(deletes_path)],
        )

        delta = normalize_delta_layer_metadata(
            {
                "enabled": True,
                "paths": {
                    "updates": [str(first_update_path), str(second_update_path)],
                    "deletes": [str(deletes_path)],
                },
            }
        )
        base_sql = f"SELECT * FROM read_parquet('{str(base_path).replace(chr(39), chr(39) + chr(39))}')"
        overlay_sql = build_delta_overlay_sql(
            base_sql=base_sql,
            delta_layer=delta,
            bucket="unused",
            sql_literal=lambda value: value.replace("'", "''"),
        )
        rows = con.execute(
            f"""
            SELECT griidai_fid, NAME, status
            FROM ({overlay_sql})
            ORDER BY griidai_fid
            """
        ).fetchall()

    assert rows == [
        ("1", "alpha", "new"),
        ("2", "beta-approved", "approved"),
    ]


def test_duckdb_service_projection_reads_effective_delta_view():
    try:
        import duckdb
    except ModuleNotFoundError:
        return

    import tempfile
    from pathlib import Path
    from types import SimpleNamespace

    from app.services.duckdb_service import DuckDBService

    overlay = merge_schema_overlay(
        empty_schema_overlay(),
        renames={"NAME": "label"},
        hidden_columns=["value"],
        added_columns=[{"name": "review_status", "type": "VARCHAR", "default": "new"}],
        updated_at="2026-06-07T00:00:00Z",
    )

    with tempfile.TemporaryDirectory(prefix="griidai-read-model-test-") as temp_dir:
        root = Path(temp_dir)
        base_path = root / "base.parquet"
        updates_path = root / "updates.parquet"
        deletes_path = root / "deletes.parquet"
        inserts_path = root / "inserts.parquet"

        con = duckdb.connect()
        con.execute(
            """
            COPY (
                SELECT * FROM (
                    VALUES
                    ('1', 'alpha', 10),
                    ('2', 'beta', 20),
                    ('3', 'gamma', 30)
                ) AS t(griidai_fid, NAME, value)
            ) TO ? (FORMAT PARQUET)
            """,
            [str(base_path)],
        )
        con.execute(
            """
            COPY (
                SELECT * FROM (
                    VALUES ('2', 'beta-updated', 25, 'done', 4)
                ) AS t(griidai_fid, NAME, value, review_status, _griidai_edit_seq)
            ) TO ? (FORMAT PARQUET)
            """,
            [str(updates_path)],
        )
        con.execute(
            """
            COPY (
                SELECT * FROM (
                    VALUES ('3', 5)
                ) AS t(griidai_fid, _griidai_edit_seq)
            ) TO ? (FORMAT PARQUET)
            """,
            [str(deletes_path)],
        )
        con.execute(
            """
            COPY (
                SELECT * FROM (
                    VALUES ('5', 'epsilon', 50, 'inserted', 6)
                ) AS t(griidai_fid, NAME, value, review_status, _griidai_edit_seq)
            ) TO ? (FORMAT PARQUET)
            """,
            [str(inserts_path)],
        )

        delta = normalize_delta_layer_metadata(
            {
                "enabled": True,
                "schema_overlay": overlay,
                "paths": {
                    "updates": [str(updates_path)],
                    "deletes": [str(deletes_path)],
                    "inserts": [str(inserts_path)],
                },
            }
        )
        asset = SimpleNamespace(
            id="asset-for-test",
            metadata_={
                "schema": [
                    {"name": "griidai_fid", "type": "VARCHAR"},
                    {"name": "NAME", "type": "VARCHAR"},
                    {"name": "value", "type": "INTEGER"},
                ],
                "tile_runtime": {"delta_layer": delta},
            },
        )
        service = DuckDBService()
        base_sql = f"SELECT * FROM read_parquet('{str(base_path).replace(chr(39), chr(39) + chr(39))}')"
        merged_sql = service._apply_delta_overlay_sql(asset, base_sql, "unused")
        available_columns = {
            str(row[0])
            for row in con.execute(f"DESCRIBE SELECT * FROM ({merged_sql})").fetchall()
        }
        projection = service._asset_user_projection_sql(asset, available_columns)
        rows = con.execute(
            f"""
            SELECT {projection}
            FROM ({merged_sql})
            ORDER BY griidai_fid
            """
        ).fetchall()
        columns = [desc[0] for desc in con.description]

    assert columns == ["griidai_fid", "label", "review_status"]
    assert rows == [
        ("1", "alpha", "new"),
        ("2", "beta-updated", "done"),
        ("5", "epsilon", "inserted"),
    ]


def test_file_rows_detects_delta_row_count_changes():
    try:
        from app.api.v1.files import _delta_layer_changes_row_count
    except ModuleNotFoundError as exc:
        if exc.name in {"anyio", "dotenv", "pydantic"}:
            return
        raise

    assert not _delta_layer_changes_row_count({})
    assert not _delta_layer_changes_row_count(
        {
            "tile_runtime": {
                "delta_layer": {
                    "enabled": True,
                    "paths": {"updates": ["updates.parquet"]},
                }
            }
        }
    )
    assert _delta_layer_changes_row_count(
        {
            "tile_runtime": {
                "delta_layer": {
                    "enabled": True,
                    "paths": {"deletes": ["deletes.parquet"]},
                }
            }
        }
    )
    assert _delta_layer_changes_row_count(
        {
            "delta_layer": {
                "enabled": True,
                "paths": {"inserts": ["inserts.parquet"]},
            }
        }
    )


def test_edit_layer_sdk_resolves_runtime_alias_and_records_schema_edit():
    try:
        from app.core.execution.payload import TaskExecutionContext
        from app.sdk import runtime as sdk_runtime
        from app.services.gis.vector import edit_layer as edit_layer_service
    except ModuleNotFoundError as exc:
        if exc.name in {"dotenv", "pydantic", "sqlalchemy"}:
            return
        raise

    session_id = "11111111-1111-1111-1111-111111111111"
    user_id = "22222222-2222-2222-2222-222222222222"
    asset_id = "33333333-3333-3333-3333-333333333333"
    calls = []

    async def fake_rename_vector_column_overlay(**kwargs):
        calls.append(kwargs)
        return {
            "asset_id": kwargs["asset_id"],
            "operation": "rename_column",
            "old_name": kwargs["old_name"],
            "new_name": kwargs["new_name"],
            "schema_version": 2,
            "tile_version": 3,
        }

    original = edit_layer_service.rename_vector_column_overlay
    edit_layer_service.rename_vector_column_overlay = fake_rename_vector_column_overlay
    try:
        sdk_runtime.initialize_context(
            TaskExecutionContext(
                external_id="test",
                session_id=session_id,
                user_id=user_id,
                asset_aliases={"AABCDEF": asset_id},
            )
        )
        result = sdk_runtime.storage.edit_layer.rename_column("AABCDEF", "NAME", "embaby")
    finally:
        sdk_runtime.reset_context()
        edit_layer_service.rename_vector_column_overlay = original

    assert result["ok"] is True
    assert result["operation"] == "rename_column"
    assert result["asset_id"] == asset_id
    assert calls == [
        {
            "asset_id": asset_id,
            "session_id": session_id,
            "user_id": user_id,
            "old_name": "NAME",
            "new_name": "embaby",
            "actor": "sdk.storage.edit_layer.rename_column",
        }
    ]


def test_run_tool_function_can_call_edit_layer_sdk_rename():
    try:
        from app.core.execution.payload import TaskExecutionContext
        from app.core.execution.utils import run_tool_function
        from app.sdk import runtime as sdk_runtime
        from app.services.gis.vector import edit_layer as edit_layer_service
    except ModuleNotFoundError as exc:
        if exc.name in {"dotenv", "pydantic"}:
            return
        raise

    session_id = "11111111-1111-1111-1111-111111111111"
    asset_id = "33333333-3333-3333-3333-333333333333"
    calls = []

    async def fake_rename_vector_column_overlay(**kwargs):
        calls.append(kwargs)
        return {
            "asset_id": kwargs["asset_id"],
            "operation": "rename_column",
            "old_name": kwargs["old_name"],
            "new_name": kwargs["new_name"],
            "schema_version": 7,
            "tile_version": 8,
        }

    def generated_tool():
        from app.sdk import storage

        return storage.edit_layer.rename_column("AABCDEF", "NAME", "embaby")

    original = edit_layer_service.rename_vector_column_overlay
    edit_layer_service.rename_vector_column_overlay = fake_rename_vector_column_overlay
    try:
        sdk_runtime.initialize_context(
            TaskExecutionContext(
                external_id="test",
                session_id=session_id,
                asset_aliases={"AABCDEF": asset_id},
            )
        )
        result = run_tool_function(generated_tool, {})
    finally:
        sdk_runtime.reset_context()
        edit_layer_service.rename_vector_column_overlay = original

    assert result["status"] == "SUCCESS"
    assert result["payload"]["ok"] is True
    assert result["payload"]["operation"] == "rename_column"
    assert result["payload"]["asset_id"] == asset_id
    assert calls[0]["asset_id"] == asset_id
    assert calls[0]["session_id"] == session_id


def test_run_tool_function_can_call_core_edit_layer_sdk_operations():
    try:
        from app.core.execution.payload import TaskExecutionContext
        from app.core.execution.utils import run_tool_function
        from app.sdk import runtime as sdk_runtime
        from app.services.gis.vector import edit_layer as edit_layer_service
    except ModuleNotFoundError as exc:
        if exc.name in {"dotenv", "pydantic"}:
            return
        raise

    session_id = "11111111-1111-1111-1111-111111111111"
    user_id = "22222222-2222-2222-2222-222222222222"
    asset_id = "33333333-3333-3333-3333-333333333333"
    calls = []

    async def fake_add_vector_column_overlay(**kwargs):
        calls.append(("add_column", kwargs))
        return {"asset_id": kwargs["asset_id"], "operation": "add_column"}

    async def fake_hide_vector_column_overlay(**kwargs):
        calls.append(("hide_column", kwargs))
        return {"asset_id": kwargs["asset_id"], "operation": "hide_column"}

    async def fake_update_vector_rows_overlay(**kwargs):
        calls.append(("update_rows", kwargs))
        return {"asset_id": kwargs["asset_id"], "operation": "update_rows"}

    async def fake_delete_vector_rows_overlay(**kwargs):
        calls.append(("delete_rows", kwargs))
        return {"asset_id": kwargs["asset_id"], "operation": "delete_rows"}

    async def fake_insert_vector_rows_overlay(**kwargs):
        calls.append(("insert_rows", kwargs))
        return {"asset_id": kwargs["asset_id"], "operation": "insert_rows"}

    def generated_tool():
        from app.sdk import storage

        return {
            "add": storage.edit_layer.add_column("AABCDEF", "score", "DOUBLE", default=0),
            "hide": storage.edit_layer.hide_column("AABCDEF", "internal_note"),
            "update": storage.edit_layer.update_rows(
                "AABCDEF",
                fids=["fid-1", "fid-2"],
                values={"status": "reviewed"},
            ),
            "delete": storage.edit_layer.delete_rows("AABCDEF", ["fid-3"]),
            "insert": storage.edit_layer.insert_rows(
                "AABCDEF",
                [{"geometry_wkt": "POINT (0 0)", "properties": {"name": "new point"}}],
            ),
        }

    originals = {
        "add_vector_column_overlay": edit_layer_service.add_vector_column_overlay,
        "hide_vector_column_overlay": edit_layer_service.hide_vector_column_overlay,
        "update_vector_rows_overlay": edit_layer_service.update_vector_rows_overlay,
        "delete_vector_rows_overlay": edit_layer_service.delete_vector_rows_overlay,
        "insert_vector_rows_overlay": edit_layer_service.insert_vector_rows_overlay,
    }
    edit_layer_service.add_vector_column_overlay = fake_add_vector_column_overlay
    edit_layer_service.hide_vector_column_overlay = fake_hide_vector_column_overlay
    edit_layer_service.update_vector_rows_overlay = fake_update_vector_rows_overlay
    edit_layer_service.delete_vector_rows_overlay = fake_delete_vector_rows_overlay
    edit_layer_service.insert_vector_rows_overlay = fake_insert_vector_rows_overlay
    try:
        sdk_runtime.initialize_context(
            TaskExecutionContext(
                external_id="test",
                session_id=session_id,
                user_id=user_id,
                asset_aliases={"AABCDEF": asset_id},
            )
        )
        result = run_tool_function(generated_tool, {})
    finally:
        sdk_runtime.reset_context()
        for name, original in originals.items():
            setattr(edit_layer_service, name, original)

    assert result["status"] == "SUCCESS"
    assert [name for name, _ in calls] == [
        "add_column",
        "hide_column",
        "update_rows",
        "delete_rows",
        "insert_rows",
    ]
    assert result["payload"]["add"]["ok"] is True
    assert result["payload"]["update"]["operation"] == "update_rows"
    for _, kwargs in calls:
        assert kwargs["asset_id"] == asset_id
        assert kwargs["session_id"] == session_id
        assert kwargs["user_id"] == user_id
        assert kwargs["actor"].startswith("sdk.storage.edit_layer.")
    assert calls[0][1]["name"] == "score"
    assert calls[0][1]["column_type"] == "DOUBLE"
    assert calls[0][1]["default"] == 0
    assert calls[2][1]["updates"] == [
        {"fid": "fid-1", "values": {"status": "reviewed"}},
        {"fid": "fid-2", "values": {"status": "reviewed"}},
    ]
    assert calls[3][1]["fids"] == ["fid-3"]
    assert calls[4][1]["rows"] == [
        {"geometry_wkt": "POINT (0 0)", "properties": {"name": "new point"}}
    ]


def test_run_tool_function_can_call_edit_layer_sdk_compact():
    try:
        from app.core.execution.payload import TaskExecutionContext
        from app.core.execution.utils import run_tool_function
        from app.sdk import runtime as sdk_runtime
        from app.services.gis.vector import compaction as compaction_service
    except ModuleNotFoundError as exc:
        if exc.name in {"dotenv", "pydantic", "sqlalchemy"}:
            return
        raise

    session_id = "11111111-1111-1111-1111-111111111111"
    user_id = "22222222-2222-2222-2222-222222222222"
    asset_id = "33333333-3333-3333-3333-333333333333"
    calls = []

    async def fake_compact_vector_delta_layer(**kwargs):
        calls.append(kwargs)
        return {
            "asset_id": kwargs["asset_id"],
            "operation": "compaction",
            "row_count": 12,
            "tile_version": 9,
            "data_version": 4,
            "schema_version": 3,
            "delta_layer": {"status": "compacted", "compaction_required": False},
        }

    def generated_tool():
        from app.sdk import storage

        return storage.edit_layer.compact("AABCDEF", force=True)

    original = compaction_service.compact_vector_delta_layer
    compaction_service.compact_vector_delta_layer = fake_compact_vector_delta_layer
    try:
        sdk_runtime.initialize_context(
            TaskExecutionContext(
                external_id="test",
                session_id=session_id,
                user_id=user_id,
                asset_aliases={"AABCDEF": asset_id},
            )
        )
        result = run_tool_function(generated_tool, {})
    finally:
        sdk_runtime.reset_context()
        compaction_service.compact_vector_delta_layer = original

    assert result["status"] == "SUCCESS"
    assert result["payload"]["ok"] is True
    assert result["payload"]["operation"] == "compaction"
    assert result["payload"]["row_count"] == 12
    assert calls == [
        {
            "asset_id": asset_id,
            "session_id": session_id,
            "user_id": user_id,
            "actor": "sdk.storage.edit_layer.compact",
            "force": True,
        }
    ]


def test_compaction_helpers_detect_changes_and_filter_attributes():
    try:
        from app.services.gis.vector.compaction import (
            _compaction_projection_sql,
            _attribute_columns,
            delta_layer_has_materialized_changes,
        )
    except ModuleNotFoundError as exc:
        if exc.name in {"dotenv", "pydantic", "sqlalchemy"}:
            return
        raise

    assert not delta_layer_has_materialized_changes({"enabled": True})
    assert delta_layer_has_materialized_changes(
        {
            "enabled": True,
            "paths": {"inserts": ["sessions/s/assets/a/delta_layer/inserts_000001.parquet"]},
        }
    )
    assert delta_layer_has_materialized_changes(
        {
            "enabled": True,
            "schema_overlay": {"renames": {"NAME": "label"}},
        }
    )
    assert _attribute_columns(
        [
            "griidai_fid",
            "name",
            "bbox_xmin",
            "bbox_xmax",
            "bbox_ymin",
            "bbox_ymax",
            "min_zoom",
            "max_zoom",
            "layer_name",
            "geometry",
            "score",
        ]
    ) == ["name", "score"]
    projection = _compaction_projection_sql(
        metadata={
            "schema": [
                {"name": "griidai_fid", "type": "VARCHAR"},
                {"name": "NAME", "type": "VARCHAR"},
                {"name": "geometry", "type": "GEOMETRY"},
            ],
            "geom_col": "geometry",
        },
        delta_layer={
            "enabled": True,
            "schema_overlay": {"renames": {"NAME": "label"}},
        },
        available_columns={
            "griidai_fid",
            "NAME",
            "bbox_xmin",
            "bbox_ymin",
            "bbox_xmax",
            "bbox_ymax",
            "min_zoom",
            "max_zoom",
            "layer_name",
            "geometry",
        },
    )
    assert '"NAME" AS "label"' in projection
    assert '"bbox_xmin" AS "bbox_xmin"' in projection
    assert '"geometry" AS "geometry"' in projection


def test_compaction_upload_plan_keeps_canonical_partitioned_parts_as_data():
    try:
        from types import SimpleNamespace
        import tempfile
        from pathlib import Path

        from app.services.gis.vector.compaction import _build_runtime_upload_plan
    except ModuleNotFoundError as exc:
        if exc.name in {"dotenv", "pydantic", "sqlalchemy"}:
            return
        raise

    with tempfile.TemporaryDirectory(prefix="griidai-compaction-plan-test-") as temp_dir:
        root = Path(temp_dir)
        source = root / "compacted.parquet"
        hints = root / "compacted.yosegi_hints.json"
        index = root / "row_group_index.parquet"
        part_0 = root / "data" / "intro_band=low_intro" / "part_0000.parquet"
        part_1 = root / "data" / "intro_band=high_intro" / "part_0000.parquet"
        part_0.parent.mkdir(parents=True)
        part_1.parent.mkdir(parents=True)
        for path in (source, hints, index, part_0, part_1):
            path.write_bytes(b"test-bytes")

        asset = SimpleNamespace(
            id="asset-1",
            session_id="session-1",
            name="Roads",
        )
        runtime = {
            "layout": "canonical_partitioned_geoparquet",
            "layer_name": "Roads",
            "tile_version": 3,
            "data_version": 4,
            "schema_version": 5,
            "runtime_schema_mode": "canonical_full",
            "explicit_path_count": 2,
            "partitioned": True,
            "data_partitioned": True,
            "row_group_index_path": "row_group_index.parquet",
        }
        plan = _build_runtime_upload_plan(
            asset=asset,
            metadata={"bounds_wgs84": [0, 0, 1, 1]},
            runtime=runtime,
            runtime_specs=[
                {
                    "path": part_0,
                    "relative_path": "data/intro_band=low_intro/part_0000.parquet",
                    "artifact_purpose": "data",
                    "part_id": "low_intro:0",
                    "runtime_path_id": "low_intro:0",
                    "zoom_band": "low_intro",
                    "part_index": 0,
                    "file_size_bytes": part_0.stat().st_size,
                },
                {
                    "path": part_1,
                    "relative_path": "data/intro_band=high_intro/part_0000.parquet",
                    "artifact_purpose": "data",
                    "part_id": "high_intro:0",
                    "runtime_path_id": "high_intro:0",
                    "zoom_band": "high_intro",
                    "part_index": 0,
                    "file_size_bytes": part_1.stat().st_size,
                },
            ],
            hints_path=hints,
            source_path=source,
            validation={"row_count": 2, "bounds_wgs84": [0, 0, 1, 1]},
            metadata_after={},
            previous_paths=["old.parquet"],
            compaction_token="compact_test",
        )

    data_items = [item for item in plan if item["purpose"] == "data"]

    assert len(data_items) == 2
    assert all(item["storage_path"].startswith("sessions/session-1/assets/asset-1/compacted/compact_test/data/") for item in data_items)
    assert {item["file_metadata"]["partition_role"] for item in data_items} == {"canonical_data_part"}
    assert any(item["purpose"] == "tile_runtime_hints" for item in plan)
    assert any(item["purpose"] == "tile_runtime_index" for item in plan)
    assert not any(item["storage_path"].endswith("asset-1.compacted.parquet") for item in plan)


def test_compaction_upload_plan_keeps_single_runtime_as_one_data_file():
    try:
        from types import SimpleNamespace
        import tempfile
        from pathlib import Path

        from app.services.gis.vector.compaction import _build_runtime_upload_plan
    except ModuleNotFoundError as exc:
        if exc.name in {"dotenv", "pydantic", "sqlalchemy"}:
            return
        raise

    with tempfile.TemporaryDirectory(prefix="griidai-compaction-single-plan-test-") as temp_dir:
        root = Path(temp_dir)
        source = root / "compacted.parquet"
        hints = root / "compacted.yosegi_hints.json"
        source.write_bytes(b"source-bytes")
        hints.write_bytes(b"{}")

        asset = SimpleNamespace(
            id="asset-2",
            session_id="session-2",
            name="Buildings",
        )
        runtime = {
            "layout": "single_runtime_ready_parquet",
            "layer_name": "Buildings",
            "tile_version": 8,
            "data_version": 9,
            "schema_version": 10,
            "runtime_schema_mode": "canonical_runtime_ready",
            "explicit_path_count": 1,
            "partitioned": False,
            "data_partitioned": False,
            "single_runtime_part": {
                "runtime_path_id": "canonical",
                "zoom_band": "canonical",
                "part_index": 0,
                "bbox": [0, 0, 1, 1],
                "feature_min_zoom": 13,
                "feature_max_zoom": 22,
            },
        }
        plan = _build_runtime_upload_plan(
            asset=asset,
            metadata={"bounds_wgs84": [0, 0, 1, 1]},
            runtime=runtime,
            runtime_specs=[],
            hints_path=hints,
            source_path=source,
            validation={"row_count": 2, "bounds_wgs84": [0, 0, 1, 1]},
            metadata_after={"geometry_types": ["Polygon"]},
            previous_paths=["old.parquet"],
            compaction_token="compact_test",
        )

    data_items = [item for item in plan if item["purpose"] == "data"]

    assert len(data_items) == 1
    assert data_items[0]["storage_path"].endswith("asset-2.compacted.parquet")
    assert data_items[0]["file_metadata"]["tile_storage_layout"] == "single_runtime_ready_parquet"
    assert data_items[0]["file_metadata"]["runtime_path_id"] == "canonical"
    assert any(item["purpose"] == "tile_runtime_hints" for item in plan)


def test_refresh_compaction_status_marks_edit_count_and_sidecar_thresholds():
    try:
        from app.services.gis.vector import edit_layer as edit_layer_service
    except ModuleNotFoundError as exc:
        if exc.name in {"dotenv", "pydantic", "sqlalchemy"}:
            return
        raise

    delta_layer = {
        "edit_seq": 2,
        "stats": {"insert_count": 1, "byte_size": 100},
        "paths": {"inserts": ["a.parquet", "b.parquet"]},
        "compaction": {
            "max_bytes": 1000,
            "max_edit_ratio": 0.9,
            "max_edit_count": 2,
            "max_sidecar_count": 2,
        },
    }
    edit_layer_service._refresh_compaction_status(delta_layer, {"feature_count": 10})

    compaction = delta_layer["compaction"]
    assert compaction["required"] is True
    assert "edit_count_exceeded" in compaction["reasons"]
    assert "sidecar_count_exceeded" in compaction["reasons"]
    assert compaction["operation_count"] == 2
    assert compaction["sidecar_count"] == 2


def test_auto_compaction_hook_runs_when_enabled_and_required():
    try:
        import asyncio

        from app.core.config import settings
        from app.services.gis.vector import compaction as compaction_service
        from app.services.gis.vector import edit_layer as edit_layer_service
    except ModuleNotFoundError as exc:
        if exc.name in {"dotenv", "pydantic", "sqlalchemy"}:
            return
        raise

    calls = []

    async def fake_compact_vector_delta_layer(**kwargs):
        calls.append(kwargs)
        return {
            "asset_id": kwargs["asset_id"],
            "operation": "compaction",
            "row_count": 20,
            "file_size_bytes": 1234,
            "storage_path": "sessions/s/assets/a/compacted/a.parquet",
            "tile_version": 10,
            "data_version": 8,
            "schema_version": 6,
            "delta_layer": {"status": "compacted", "compaction_required": False},
        }

    old_enabled = settings.vector_tiles.delta_auto_compact_enabled
    old_mode = settings.vector_tiles.delta_auto_compact_mode
    original = compaction_service.compact_vector_delta_layer
    settings.vector_tiles.delta_auto_compact_enabled = True
    settings.vector_tiles.delta_auto_compact_mode = "inline"
    compaction_service.compact_vector_delta_layer = fake_compact_vector_delta_layer
    try:
        result = asyncio.run(
            edit_layer_service._maybe_auto_compact_after_edit(
                result={"asset_id": "a", "operation": "insert_rows"},
                asset_id="a",
                session_id="s",
                user_id="u",
                delta_layer={"compaction": {"required": True, "reasons": ["edit_count_exceeded"]}},
                actor="test.edit",
            )
        )
    finally:
        settings.vector_tiles.delta_auto_compact_enabled = old_enabled
        settings.vector_tiles.delta_auto_compact_mode = old_mode
        compaction_service.compact_vector_delta_layer = original

    assert result["auto_compaction"]["status"] == "succeeded"
    assert result["tile_version"] == 10
    assert result["delta_layer"]["status"] == "compacted"
    assert calls == [
        {
            "asset_id": "a",
            "session_id": "s",
            "user_id": "u",
            "actor": "test.edit.auto_compact",
            "force": True,
        }
    ]


def test_auto_compaction_hook_queues_background_task_when_configured():
    try:
        import asyncio

        from app.core.config import settings
        from app.core.celery.celery_app import celery_app
        from app.services.gis.vector import edit_layer as edit_layer_service
    except ModuleNotFoundError as exc:
        if exc.name in {"celery", "dotenv", "pydantic", "sqlalchemy"}:
            return
        raise

    calls = []

    class _FakeAsyncResult:
        id = "celery-task-1"

    def fake_send_task(name, args=None, **kwargs):
        calls.append((name, args, kwargs))
        return _FakeAsyncResult()

    old_enabled = settings.vector_tiles.delta_auto_compact_enabled
    old_mode = settings.vector_tiles.delta_auto_compact_mode
    original_send_task = celery_app.send_task
    settings.vector_tiles.delta_auto_compact_enabled = True
    settings.vector_tiles.delta_auto_compact_mode = "background"
    celery_app.send_task = fake_send_task
    try:
        result = asyncio.run(
            edit_layer_service._maybe_auto_compact_after_edit(
                result={"asset_id": "a", "operation": "insert_rows"},
                asset_id="a",
                session_id="s",
                user_id="u",
                delta_layer={"compaction": {"required": True, "reasons": ["edit_count_exceeded"]}},
                actor="test.edit",
            )
        )
    finally:
        settings.vector_tiles.delta_auto_compact_enabled = old_enabled
        settings.vector_tiles.delta_auto_compact_mode = old_mode
        celery_app.send_task = original_send_task

    assert result["auto_compaction"]["status"] == "queued"
    assert result["auto_compaction"]["task_id"] == "celery-task-1"
    assert calls == [
        (
            "compact_vector_delta_layer_task",
            ["a", "s", "u", "test.edit.auto_compact", True],
            {},
        )
    ]
