"""Centralized schema utilities for handling legacy (dict) and modern (ordered list) formats."""

from __future__ import annotations
from typing import Any, Dict, List, Union, Mapping


_CANONICAL = {
    # bool
    "bool": "BOOLEAN",
    "boolean": "BOOLEAN",
    "bool_": "BOOLEAN",
    # ints
    "int": "BIGINT",
    "integer": "INTEGER",
    "int8": "TINYINT",
    "int16": "SMALLINT",
    "int32": "INTEGER",
    "int64": "BIGINT",
    "uint8": "UTINYINT",
    "uint16": "USMALLINT",
    "uint32": "UINTEGER",
    "uint64": "UBIGINT",
    "bigint": "BIGINT",
    "smallint": "SMALLINT",
    "tinyint": "TINYINT",
    "uinteger": "UINTEGER",
    "ubigint": "UBIGINT",
    "long": "BIGINT",
    # floats
    "float16": "REAL",
    "float32": "REAL",
    "float64": "DOUBLE",
    "float": "DOUBLE",
    "double": "DOUBLE",
    # decimals
    "decimal": "DECIMAL",
    "numeric": "DECIMAL",
    # strings
    "string": "VARCHAR",
    "utf8": "VARCHAR",
    "large_string": "VARCHAR",
    "text": "VARCHAR",
    "varchar": "VARCHAR",
    "char": "VARCHAR",
    "str": "VARCHAR",
    # binary
    "binary": "BLOB",
    "large_binary": "BLOB",
    "varbinary": "BLOB",
    "blob": "BLOB",
    # dates/times
    "date": "DATE",
    "timestamp": "TIMESTAMP",
    "timestamp[us]": "TIMESTAMP",
    "timestamp[ms]": "TIMESTAMP",
    "timestamp[ns]": "TIMESTAMP",
    "time": "TIME",
    "timedelta": "INTERVAL",
    "duration": "INTERVAL",
    # geometry
    "geometry": "GEOMETRY",
}


def _normalize_type(t: str) -> str:
    """Normalize common type names to canonical DuckDB types."""
    t = str(t).lower().strip()
    if not t:
        return "VARCHAR"
    # Preserve existing DuckDB complex types
    if t.startswith(("struct", "list", "map", "union")):
        return t.upper()
    # Handle array types like "int64[]" -> "BIGINT" (simplified for now)
    if "[" in t and "]" in t:
        t = t.split("[", 1)[0]
    return _CANONICAL.get(t, t.upper())


def normalize_schema_to_list(schema: Union[Dict[str, Any], List[Dict[str, Any]], None]) -> List[str]:
    """Extract ordered column names from schema, supporting both legacy dict and new list formats."""
    if not schema:
        return []
    if isinstance(schema, list):
        return [item["name"] for item in schema]
    # Legacy dict fallback
    return list(schema.keys())


def get_schema_item_type(schema: Union[Dict[str, Any], List[Dict[str, Any]], None], col_name: str) -> str | None:
    """Return the type string for a specific column in either schema format."""
    if not schema or not col_name:
        return None
    if isinstance(schema, list):
        return next((item["type"] for item in schema if item["name"] == col_name), None)
    return schema.get(col_name)


def normalize_schema_types(
    schema: Mapping[str, str] | list[dict[str, str]] | None
) -> Dict[str, str] | list[dict[str, str]]:
    """Return a new schema with normalized type names, supporting both dict and list formats."""
    if not schema:
        return [] if isinstance(schema, list) else {}

    if isinstance(schema, list):
        return [{"name": item["name"], "type": _normalize_type(str(item["type"]))} for item in schema]

    return {col: _normalize_type(str(tp)) for col, tp in schema.items()}
