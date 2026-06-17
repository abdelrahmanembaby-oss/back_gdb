from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import HTTPException
from pydantic import Field

from app.core.agents.tools.base import internal_tool
from app.core.execution.contracts import ToolResult
from app.sdk import runtime as sdk_runtime
from app.services.database import database_service
from app.services.gis.gdb_brain import inspect_container_manifest as inspect_manifest_service
from app.services.gis.gdb_brain import resolve_asset_handle_to_uuid
from app.services.gis.gdb_brain import resolve_domain_label, resolve_gdb_target as resolve_gdb_target_service
from app.services.gis.vector.edit_layer import vector_edit_layer_service


class GdbToolResult(ToolResult):
    payload: dict[str, Any] = Field(default_factory=dict)


def _session_uuid() -> UUID:
    return UUID(str(sdk_runtime.get_session_id()))


def _tool_failure(exc: Exception) -> GdbToolResult:
    detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
    if isinstance(detail, dict):
        message = str(detail)
        payload = detail
    else:
        message = str(detail)
        payload = {"error": message}
    return GdbToolResult(message=message, status="FAILURE", payload=payload)


@internal_tool(is_background=False, display_name="Inspect GDB Container")
async def inspect_container_manifest(asset_id: str) -> GdbToolResult:
    """Inspect a FileGDB parent container and list its usable child layers, tables, domains, subtypes, relationships, and attachments."""
    try:
        async with database_service.get_session_maker() as db:
            session_id = _session_uuid()
            resolved_asset_id = await resolve_asset_handle_to_uuid(
                db,
                session_id=session_id,
                handle=asset_id,
                container_only=True,
            )
            manifest = await inspect_manifest_service(db, session_id=session_id, asset_id=resolved_asset_id)
        return GdbToolResult(message="Container manifest loaded.", payload=manifest)
    except Exception as exc:
        return _tool_failure(exc)


@internal_tool(is_background=False, display_name="Resolve GDB Target")
async def resolve_gdb_target(
    query: str,
    container_asset_id: str | None = None,
    require_editable: bool = False,
) -> GdbToolResult:
    """Resolve a user layer/table reference to a FileGDB child asset. Use before any GDB query or edit."""
    try:
        async with database_service.get_session_maker() as db:
            session_id = _session_uuid()
            resolved_container_id = (
                await resolve_asset_handle_to_uuid(db, session_id=session_id, handle=container_asset_id, container_only=True)
                if container_asset_id
                else None
            )
            resolved = await resolve_gdb_target_service(
                db,
                session_id=session_id,
                query=query,
                container_asset_id=resolved_container_id,
                require_editable=require_editable,
            )
        return GdbToolResult(
            message="GDB target resolved.",
            payload={
                "asset_id": str(resolved.asset_id),
                "name": resolved.name,
                "kind": resolved.kind,
                "editable": resolved.editable,
                "non_editable_reason": resolved.reason,
                "metadata": resolved.metadata,
            },
        )
    except Exception as exc:
        return _tool_failure(exc)


@internal_tool(is_background=False, display_name="Plan GDB Query")
async def plan_gdb_query(
    target: str,
    field: str | None = None,
    value: Any = None,
    container_asset_id: str | None = None,
) -> GdbToolResult:
    """Build a safe query plan for a FileGDB child layer, converting domain labels to stored codes where possible."""
    try:
        async with database_service.get_session_maker() as db:
            session_id = _session_uuid()
            resolved_container_id = (
                await resolve_asset_handle_to_uuid(db, session_id=session_id, handle=container_asset_id, container_only=True)
                if container_asset_id
                else None
            )
            resolved = await resolve_gdb_target_service(
                db,
                session_id=session_id,
                query=target,
                container_asset_id=resolved_container_id,
                require_editable=False,
            )
        converted = resolve_domain_label(resolved.metadata, field, value) if field else value
        return GdbToolResult(
            message="GDB query plan created.",
            payload={
                "target_asset_id": str(resolved.asset_id),
                "target_name": resolved.name,
                "field": field,
                "input_value": value,
                "stored_value": converted,
                "use_query_dataset": True,
                "notes": ["Use labels in user-facing responses; use stored_value internally."],
            },
        )
    except Exception as exc:
        return _tool_failure(exc)


@internal_tool(is_background=False, display_name="Dry Run GDB Edit")
async def dry_run_gdb_edit(
    operation: str,
    asset_id: str | None = None,
    target: str | None = None,
    container_asset_id: str | None = None,
    fids: list[str] | None = None,
    column: str | None = None,
    value: Any = None,
    rows: list[dict[str, Any]] | None = None,
    filter_field: str | None = None,
    filter_value: Any = None,
) -> GdbToolResult:
    """Validate and estimate a FileGDB child edit. Use target/child asset alias, not the parent GDB alias. Supports filter_field/filter_value for update selection."""
    try:
        async with database_service.get_session_maker() as db:
            session_id = _session_uuid()
            handle = target or asset_id
            if not handle:
                raise HTTPException(status_code=400, detail="dry_run_gdb_edit requires target or asset_id")
            resolved_container_id = (
                await resolve_asset_handle_to_uuid(db, session_id=session_id, handle=container_asset_id, container_only=True)
                if container_asset_id
                else None
            )
            resolved = await resolve_gdb_target_service(
                db,
                session_id=session_id,
                query=handle,
                container_asset_id=resolved_container_id,
                require_editable=True,
            )
            result = await vector_edit_layer_service.dry_run(
                db=db,
                session_id=session_id,
                asset_id=resolved.asset_id,
                operation=operation,
                fids=fids or [],
                column=column,
                value=value,
                rows=rows or [],
                filter_field=filter_field,
                filter_value=filter_value,
            )
        return GdbToolResult(message="Dry-run created. Ask the user to confirm before execution.", payload=result)
    except Exception as exc:
        return _tool_failure(exc)


@internal_tool(is_background=False, display_name="Execute GDB Edit")
async def execute_gdb_edit(asset_id: str, operation_id: str) -> GdbToolResult:
    """Execute a confirmed FileGDB child edit from a previous dry-run operation."""
    try:
        async with database_service.get_session_maker() as db:
            session_id = _session_uuid()
            resolved_asset_id = await resolve_asset_handle_to_uuid(db, session_id=session_id, handle=asset_id)
            result = await vector_edit_layer_service.execute(
                db=db,
                session_id=session_id,
                asset_id=resolved_asset_id,
                operation_id=operation_id,
            )
        return GdbToolResult(message=result.get("message") or "Edit executed.", payload=result)
    except Exception as exc:
        return _tool_failure(exc)


@internal_tool(is_background=False, display_name="List Feature Attachments")
async def list_feature_attachments(asset_id: str) -> GdbToolResult:
    """Return attachment metadata for a FileGDB child layer when attachment metadata is available."""
    async with database_service.get_session_maker() as db:
        resolved = await resolve_gdb_target_service(
            db,
            session_id=_session_uuid(),
            query=asset_id,
            require_editable=False,
        )
    meta = resolved.metadata or {}
    return GdbToolResult(
        message="Attachment metadata loaded.",
        payload={
            "asset_id": str(resolved.asset_id),
            "name": resolved.name,
            "has_attachments": bool(meta.get("has_attachments")),
            "attachment_count": int(meta.get("attachment_count") or 0),
            "attachment_table_name": meta.get("attachment_table_name"),
            "attachment_download_available": bool(meta.get("attachment_download_available")),
            "attachments": meta.get("filegdb_attachments") or meta.get("attachments") or [],
        },
    )
