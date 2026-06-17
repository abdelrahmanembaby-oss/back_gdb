from __future__ import annotations
import anyio
from app.services.duckdb_service import duckdb_service


def clean_header(c: str) -> str:
    return c.encode("utf-8", "replace").decode("utf-8")


def arrow_to_records(table) -> list[dict]:
    if table.num_rows == 0:
        return []
    import pyarrow as pa
    col_arrays = []
    for field, col in zip(table.schema, table.columns):
        vals = col.to_pylist()
        if pa.types.is_temporal(field.type):
            col_arrays.append([v.isoformat() if v is not None else None for v in vals])
        elif pa.types.is_large_binary(field.type) or pa.types.is_binary(field.type):
            col_arrays.append([f"bytes:0x{bytes(v).hex()[:50]}..." if v is not None else None for v in vals])
        else:
            col_arrays.append(vals)
    return [dict(zip(table.column_names, row)) for row in zip(*col_arrays)]


async def fetch_duckdb_rows(
    read_func,
    *,
    select_clause: str,
    page_size: int,
    offset: int,
    where_clause: str | None = None,
    where_params: list | None = None,
) -> tuple[list[str], list[dict]]:
    data_query = duckdb_service.format_query(
        read_func, 
        select=select_clause, 
        limit=page_size, 
        offset=offset,
        where=where_clause
    )
    arrow_table = await duckdb_service.run(data_query, params=where_params, fetch="arrow")
    col_names = [clean_header(c) for c in arrow_table.column_names]
    # 🚀 Offload CPU-bound conversion to threadpool
    rows = await anyio.to_thread.run_sync(arrow_to_records, arrow_table)
    return col_names, rows


async def get_rows_safe(
    *,
    read_func: str,
    columns: list[str],
    geom_col: str | None,
    offset: int,
    page_size: int,
    select_clause: str | None = None,
    where_clause: str | None = None,
    where_params: list | None = None,
) -> tuple[list[str], list[dict], int | None]:
    if not select_clause:
        if geom_col:
            other_cols = [f'"{col}"' for col in columns if col != geom_col]
            select_clause = ", ".join(other_cols) if other_cols else "1 AS _placeholder"
        else:
            select_clause = "*"

    col_names, rows = await fetch_duckdb_rows(
        read_func,
        select_clause=select_clause,
        page_size=page_size,
        offset=offset,
        where_clause=where_clause,
        where_params=where_params,
    )
    return col_names, rows, None
