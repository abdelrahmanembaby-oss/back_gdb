from typing import Optional, Any
import re
import anyio
from pydantic import BaseModel, Field
from sqlglot import exp, parse_one
from app.core.logging import logger
from app.sdk import AssetID
from app.sdk import runtime as sdk_runtime
from app.core.agents.tools.base import internal_tool
from app.core.execution.contracts import ToolResult

from app.services.duckdb_service import duckdb_service

QUERY_DATASET_DEFAULT_LIMIT = 20
QUERY_DATASET_MAX_LIMIT = 50


class QueryDatasetResult(ToolResult):
    """Result of an analytical SQL query."""
    payload: dict = Field(
        default_factory=dict,
        description="Query result payload with keys: rows (list[dict]) and total_rows (int).",
    )


class QueryDatasetSource(BaseModel):
    alias: str = Field(description="SQL table alias to use for the joined dataset.")
    asset_id: AssetID = Field(description="Asset ID for the joined dataset.")


def _quote_identifier(name: str) -> str:
    return f'"{str(name).replace("\"", "\"\"")}"'


def _apply_query_limit_policy(
    sql_query: str,
    default_limit: int = QUERY_DATASET_DEFAULT_LIMIT,
    max_limit: int = QUERY_DATASET_MAX_LIMIT,
) -> str:
    """Apply fallback and clamp policy on the outer query LIMIT."""
    def _numeric_limit_from_clause(limit_clause: exp.Limit) -> Optional[int]:
        expression = limit_clause.args.get("expression")
        if isinstance(expression, exp.Literal) and not expression.is_string:
            try:
                return int(expression.this)
            except Exception:
                return None
        count = limit_clause.args.get("count")
        if isinstance(count, exp.Literal) and not count.is_string:
            try:
                return int(count.this)
            except Exception:
                return None
        return None

    if re.search(r"\bUSING\s+SAMPLE\b", sql_query, flags=re.IGNORECASE):
        return sql_query

    try:
        parsed = parse_one(sql_query, read="duckdb")
        if not isinstance(parsed, exp.Query):
            return sql_query
        parsed = parsed.copy()

        limit_clause = parsed.args.get("limit")
        if limit_clause is None:
            parsed.set("limit", exp.Limit(expression=exp.Literal.number(default_limit)))
            return parsed.sql(dialect="duckdb")

        numeric_limit = _numeric_limit_from_clause(limit_clause)
        if numeric_limit is None:
            # Handles non-numeric limits such as LIMIT ALL.
            parsed.set("limit", exp.Limit(expression=exp.Literal.number(max_limit)))
            return parsed.sql(dialect="duckdb")
        if numeric_limit <= max_limit:
            return sql_query

        parsed.set("limit", exp.Limit(expression=exp.Literal.number(max_limit)))
        return parsed.sql(dialect="duckdb")
    except Exception:
        logger.warning("query_dataset: sqlglot parse failed for LIMIT policy; using regex fallback")
        limited = sql_query

        # LIMIT ALL -> LIMIT max_limit
        limited = re.sub(r"\bLIMIT\s+ALL\b", f"LIMIT {max_limit}", limited, flags=re.IGNORECASE)

        # LIMIT n -> clamp to max_limit
        def _clamp_limit(match: re.Match[str]) -> str:
            value = int(match.group(1))
            return f"LIMIT {min(value, max_limit)}"

        limited = re.sub(r"\bLIMIT\s+(\d+)\b", _clamp_limit, limited, flags=re.IGNORECASE)

        # FETCH FIRST/NEXT n ROWS ONLY -> clamp n to max_limit
        def _clamp_fetch(match: re.Match[str]) -> str:
            direction = match.group(1)
            value = int(match.group(2))
            return f"FETCH {direction} {min(value, max_limit)} ROWS ONLY"

        limited = re.sub(
            r"\bFETCH\s+(FIRST|NEXT)\s+(\d+)\s+ROWS\s+ONLY\b",
            _clamp_fetch,
            limited,
            flags=re.IGNORECASE,
        )

        if re.search(r"\bLIMIT\s+\d+\b", limited, flags=re.IGNORECASE):
            return limited
        if re.search(r"\bFETCH\s+(FIRST|NEXT)\s+\d+\s+ROWS\s+ONLY\b", limited, flags=re.IGNORECASE):
            return limited
        return f"{limited.rstrip().rstrip(';')} LIMIT {default_limit}"


@internal_tool(
    is_background=True,
    display_name="Query Dataset",
    failure_hint=(
        "Verify column names and the geometry column name using `get_dataset_metadata` before retrying. "
        "Use the exact column names from the schema. "
        "The primary table must be aliased as `dataset` in the query. "
        "Any additional tables referenced in the query must be declared in the `sources` parameter."
    ),
)
async def query_dataset(
    asset_id: AssetID,
    sql_query: str,
    sources: Optional[list[QueryDatasetSource]] = None,
) -> QueryDatasetResult:
    """Run an analytical DuckDB SQL query against one or more datasets.
    Returns the results in payload["rows"] with payload["total_rows"] for analysis.
    Use 'dataset' as the table name for the primary source.

    For schema inspection (column names, types, CRS, geometry type) — use
    `get_dataset_metadata` instead. Use this tool to inspect actual data values:
    distinct categories, row counts, cardinality, value ranges, and targeted
    pre-execution and post-execution spot-checks on column content.

    The outer query MUST have a LIMIT. Scalar geometry functions (ST_Area,
    ST_Length, ST_Perimeter, ST_Transform) on the returned rows are fine.
    Use run_python instead for: unbounded full-dataset aggregations, or
    spatial aggregation functions (ST_Union_Agg, ST_ConvexHull, ST_Collect).

    Supports:
    - CTEs within sql_query (WITH clauses)
    - Multi-source attribute JOINs via sources
    - Filters, column math, CASE WHEN, GROUP BY, ORDER BY, HAVING
    - Scalar geometry functions on result rows

    Not supported:
    - Schema inspection commands: DESCRIBE, PRAGMA, SHOW, information_schema queries
    - Queries without a LIMIT on the outer result

    Args:
        asset_id: Asset alias of the primary dataset.
        sql_query: DuckDB SQL using 'dataset' as the primary table alias.

    Examples:
              "SELECT status, COUNT(*) FROM dataset GROUP BY status"
              "SELECT a.name, b.region FROM dataset a JOIN regions b ON a.region_id = b.region_id"
              "WITH top AS (SELECT * FROM dataset ORDER BY pop DESC LIMIT 10) SELECT * FROM top"
        sources: Optional list of {"alias", "asset_id"} objects for joining additional datasets.
            Every non-'dataset' table name in sql_query must have a matching entry here.
            Use this only for non-geometric joins.
            Example: [{"alias": "regions", "asset_id": "A7K2M9"}]

    Returns:
        QueryDatasetResult: A result containing the query rows and total count.
    """
    import asyncio as _asyncio

    try:
        session_id = sdk_runtime.get_session_id()

        # Reject non-SELECT statements (PRAGMA, DESCRIBE, SHOW, DDL, etc.)
        try:
            parsed_stmt = parse_one(sql_query.strip(), read="duckdb")
            if not isinstance(parsed_stmt, exp.Query):
                return QueryDatasetResult(
                    message=(
                        "Query failed: only SELECT queries are supported. "
                        "Schema inspection commands (PRAGMA, DESCRIBE, SHOW) are not allowed here. "
                        "Use `get_dataset_metadata` to inspect columns, schema, CRS, and geometry type."
                    ),
                    status="FAILURE",
                )
        except Exception:
            pass  # If sqlglot can't parse it, let DuckDB fail with its own error

        # Coerce raw dicts from worker JSON args into QueryDatasetSource objects.
        # The worker bypasses Pydantic validation, so nested types arrive as plain dicts.
        if isinstance(sources, dict):
            sources = [sources]
        if sources:
            sources = [
                QueryDatasetSource.model_validate(s) if isinstance(s, dict) else s
                for s in sources
            ]

        # 1. Resolve all sources in parallel
        source_pairs: list[tuple[str, str]] = []
        seen_aliases: set[str] = set()
        for source in sources or []:
            alias = source.alias.strip()
            if not alias:
                return QueryDatasetResult(message="Query failed: each source alias must be non-empty.", status="FAILURE")
            if alias.lower() == "dataset":
                return QueryDatasetResult(message="Query failed: source alias 'dataset' is reserved for the primary dataset.", status="FAILURE")
            if alias.lower() in seen_aliases:
                return QueryDatasetResult(message=f"Query failed: duplicate source alias '{alias}'.", status="FAILURE")
            seen_aliases.add(alias.lower())
            source_pairs.append((alias, str(source.asset_id)))

        all_sources = [("dataset", str(asset_id))] + source_pairs
        results = await _asyncio.gather(*[
            duckdb_service.resolve_asset_sql(s_id, session_id)
            for _, s_id in all_sources
        ])

        primary_physical_asset = results[0][2]
        primary_target_asset = results[0][3]
        geom_col = duckdb_service.detect_geometry_column(getattr(primary_target_asset, "metadata_", None) or {})
        if not geom_col:
            geom_col = duckdb_service.detect_geometry_column(getattr(primary_physical_asset, "metadata_", None) or {})

        from app.services.gis.vector.metadata import detect_custom_geometry
        if detect_custom_geometry(sql_query, geom_col):
            return QueryDatasetResult(
                message=(
                    "Query failed: geometry-changing or geometry-relationship SQL is not allowed here. "
                    "Use scalar geometry-derived attributes only, or switch to a physical workflow for "
                    "buffers, overlays, or spatial predicates."
                ),
                status="FAILURE",
            )

        source_map = {alias: recipe for (alias, _), (recipe, *_) in zip(all_sources, results, strict=True)}

        # Validate that every non-primary table reference is declared in sources.
        import re as _re
        refs = set(_re.findall(r'(?:FROM|JOIN)\s+([a-zA-Z_][a-zA-Z0-9_]*)', sql_query, _re.IGNORECASE))
        cte_names = {m.lower() for m in _re.findall(r'\b([a-zA-Z_][a-zA-Z0-9_]*)\s+AS\s*\(', sql_query, _re.IGNORECASE)}
        declared = set(source_map.keys()) | {"dataset"} | cte_names
        sql_keywords = {"select", "where", "on", "as", "with", "lateral", "unnest"}
        undeclared = {r for r in refs if r.lower() not in declared and r.lower() not in sql_keywords}
        if undeclared:
            return QueryDatasetResult(
                message=(
                    f"Query failed: sql_query references undeclared table(s): {', '.join(sorted(undeclared))}. "
                    "Add them to sources."
                ),
                status="FAILURE",
            )

        # 2. Build final query — merge user CTEs with platform CTEs into a single WITH clause
        # to avoid invalid double-WITH: "WITH dataset AS (...) WITH top AS (...) SELECT ..."
        user_sql = sql_query.strip()
        has_user_cte = user_sql.upper().startswith("WITH ")

        ctes = [f"{alias} AS (SELECT * FROM {recipe})" for alias, recipe in source_map.items()]

        if has_user_cte:
            final_query = f"WITH {', '.join(ctes)}, {user_sql[5:].strip()}"
        else:
            final_query = f"WITH {', '.join(ctes)} {user_sql}"

        final_query = _apply_query_limit_policy(final_query)

        logger.info(f"query_dataset executing: {final_query}")

        # 3. Execute via high-performance Arrow path
        with anyio.move_on_after(60) as cancel_scope:
            arrow_table = await duckdb_service.query_to_arrow(final_query)

        if cancel_scope.cancelled_caught:
            return QueryDatasetResult(
                message="Query timed out after 60 seconds. Simplify the query or use run_python for large aggregations.",
                status="FAILURE",
            )

        # 4. Identify geometry/binary columns to strip from chat-facing output
        geom_cols = set()
        for _, (_, _, physical_asset, target_asset) in zip(all_sources, results, strict=True):
            for asset in (target_asset, physical_asset):
                meta = getattr(asset, "metadata_", None) or {}
                g_col = duckdb_service.detect_geometry_column(meta)
                if g_col:
                    geom_cols.add(g_col.lower())
                
                from app.utils.schema import normalize_schema_to_list, get_schema_item_type
                schema = meta.get("schema") or {}
                for col_name in normalize_schema_to_list(schema):
                    if str(get_schema_item_type(schema, col_name)).upper() == "GEOMETRY":
                        geom_cols.add(col_name.lower())

        # Determine which Arrow columns to keep
        import pyarrow as pa
        columns_to_keep = []
        for field in arrow_table.schema:
            name_lower = field.name.lower()
            if name_lower in geom_cols:
                continue
            # Also strip raw binary blobs
            if pa.types.is_binary(field.type) or pa.types.is_large_binary(field.type):
                continue
            columns_to_keep.append(field.name)

        if len(columns_to_keep) < len(arrow_table.column_names):
            arrow_table = arrow_table.select(columns_to_keep)

        # 5. Convert to records and serialize
        from app.services.gis.vector.preview import arrow_to_records
        from app.utils.serialization import sanitize_json_payload
        
        def _process_results_sync(table_data):
            recs = arrow_to_records(table_data)
            return sanitize_json_payload(recs)

        rows = await anyio.to_thread.run_sync(_process_results_sync, arrow_table)

        # 6. Size Guard: Prevent blowing LLM context with massive text data
        # Even 50 rows can be huge if columns contain long strings.
        import json as _json
        json_str = _json.dumps(rows)
        max_chars = 10000 # ~2.5k tokens
        
        message = f"Query executed successfully. Found {len(rows)} rows."
        if len(json_str) > max_chars:
            # Iteratively remove rows until under limit
            original_count = len(rows)
            while len(_json.dumps(rows)) > max_chars and len(rows) > 1:
                rows.pop()
            message = (
                f"Query executed successfully. Found {original_count} rows, "
                f"but truncated to {len(rows)} rows to stay within model context limits."
            )

        return QueryDatasetResult(
            message=message,
            payload={"rows": rows, "total_rows": len(rows)},
        )
    except Exception as e:
        logger.error(f"query_dataset failed: {e}", exc_info=True)
        return QueryDatasetResult(message=f"Query failed: {str(e)}", status="FAILURE")
