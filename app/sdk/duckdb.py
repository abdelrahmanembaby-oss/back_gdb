"""SDK DuckDB facade — stable entry point for tool code."""

from app.services.duckdb_service import duckdb_service as duckdb

__all__ = ["duckdb"]
