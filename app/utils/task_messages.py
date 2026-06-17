"""Standardized task message helpers and publishers."""

from typing import Any, Dict, Optional, Sequence

import json
from app.models.task import Task
from app.models.files import Asset
from app.events import publish_event, EventEnvelope, EventType
from app.core.logging import logger
from app.utils.serialization import sanitize_json_payload, cap_task_payload, TASK_PAYLOAD_MAX_CHARS
from app.services.tasks.progress_plan import build_task_runtime_metadata
from app.utils.task_cache import get_cached_task_plan
from app.constants.task_status import TaskStatus
from app.utils.task_allocation import extract_task_allocation


def _format_payload_block(payload: Any) -> str:
    if not payload:
        return ""
    capped = cap_task_payload(payload, max_chars=TASK_PAYLOAD_MAX_CHARS)
    json_payload = json.dumps(capped, indent=2, sort_keys=True, default=str)
    return f"\nPayload:\n{json_payload}"


_READ_ONLY_TOOLS: frozenset[str] = frozenset({
    "query_dataset",
    "get_dataset_metadata",
    "get_raster_pixel_statistics",
    "web_search",
    "geocode",
})

_DATA_ACQUISITION_TOOLS: frozenset[str] = frozenset({
    "nominatim_place_boundary",
    "gadm_boundary_dataset",
    "overture_dataset",
    "natural_earth_dataset",
    "worldpop_dataset",
    "srtm_dem_dataset",
    "esa_worldcover_dataset",
    "download_file",
})


def build_terminal_task_notice(
    *,
    status: str,
    task_name: str | None = None,
    result_message: str | None = None,
    display_message: str | None = None,
    payload: Any = None,
    registered_assets: Sequence[str] | None = None,
    failure_hint: str | None = None,
) -> str:
    """Build the internal terminal notice sent back into the agent graph."""
    payload_block = _format_payload_block(payload)
    if status == TaskStatus.SUCCESS.value:
        output = display_message or result_message or ""
        registered_block = ""
        if registered_assets:
            registered_block = "\nRegistered assets:\n" + "\n".join(registered_assets)
        base = (
            "SYSTEM: This is an internal task completion notice from GriidAi. "
            "Do not address the user or thank them for this message.\n"
            "Task completed!\n"
            f"Output: {output}{payload_block}{registered_block}"
        )
        if task_name in _READ_ONLY_TOOLS:
            return base
        if task_name in _DATA_ACQUISITION_TOOLS:
            return (
                base + "\n\n"
                "Validation Rule: Verify the acquired dataset is structurally correct using `get_dataset_metadata`. "
                "Check that CRS, geometry type, and feature count match expectations. "
                "If the result is empty or malformed, treat this as a failed attempt and retry with a different source or strategy — applying your retry-limit rules."
            )
        return (
            base + "\n\n"
            "Validation Rule: Before reporting success, you MUST verify that the output is logically and structurally correct. "
            "Use `get_dataset_metadata` for structural validation (feature counts, CRS, raster pixel ranges), "
            "and `query_dataset` for targeted spot-checks and geometry health checks as defined in your validation rules. "
            "If the output is empty, constant zero/null, or inconsistent with the request, treat this as a failed attempt and retry silently with a different strategy — applying your retry-limit rules. "
            "If the output is valid, proceed to report your findings to the user."
        )

    if status == TaskStatus.CANCELLED.value:
        cancel_reason = (
            display_message
            or result_message
            or ((payload or {}).get("reason") if isinstance(payload, dict) else None)
            or "Task was cancelled."
        )
        return (
            "SYSTEM: This is an internal task status notice from GriidAi. "
            "Do not address the user or thank them for this message.\n"
            f"{cancel_reason}\n"
            "The task did not complete because the user cancelled it. Acknowledge the cancellation briefly, then ask one question: "
            "why did they cancel — was it taking too long, did they change their mind, or something else? Keep it short and conversational."
        )

    content = (
        "SYSTEM: This is an internal execution failure notice from GriidAi. "
        "Do not address the user or thank them for this message.\n"
        "A tool execution did not complete successfully. Apply your execution rules: "
        "retry immediately and silently unless the failure is due to missing required inputs or unclear intent "
        "that would materially alter the final output — and only if you have not already exhausted your 3 consecutive failure limit. "
        "Do NOT report this failure or any retry to the user. "
        "Use the error to identify a different strategy — do not repeat the same approach that failed. "
        "Diagnose the failure using `query_dataset` or `get_dataset_metadata` if necessary to identify the root cause (e.g., column names, filter values). "
        "If the error is correctable (wrong method, bad parameter, missing import, syntax issue), correct it and retry. "
        "Apply your library-switch and retry-limit rules as defined in your execution rules. "
        "\n"
        f"Error: {result_message or ''}{payload_block}"
    )
    if failure_hint:
        content += f"\nTool-specific guidance: {failure_hint}"
    return content


async def publish_task_state(
    task: Task,
    override_data: Optional[Dict[str, Any]] = None,
    user_id: Optional[str] = None,
) -> None:
    """Standardized way to publish a task update to the UI.

    Broadcasts the raw task model + protocol-normalized metadata.
    """
    try:
        # Get raw data from model
        data = task.model_dump()

        # Protocol Normalization: Promote key IDs to top-level for UI stability
        data["task_id"] = data.get("id")
        data.update(await extract_task_allocation(task))

        # Extract asset_id from various possible storage locations (DB compatibility)
        details = data.get("details") or {}
        if isinstance(details, dict):
            args = details.get("args") or {}
            if isinstance(args, dict):
                asset_id = args.get("asset_id")
                if asset_id:
                    data["asset_id"] = asset_id

        # Merge overrides (e.g. real-time progress from a webhook)
        if override_data:
            data.update(override_data)
            # If override includes asset_id (direct from worker), ensure it's top-level
            if "asset_id" in override_data:
                data["asset_id"] = override_data["asset_id"]

        plan = await get_cached_task_plan(task.id)
        normalized_plan = build_task_runtime_metadata(
            task_name=task.name,
            task_details=task.details if isinstance(task.details, dict) else None,
            plan=plan,
        )
        data.update(
            {
                "display_name": normalized_plan.get("display_name"),
                "total_steps": normalized_plan.get("total_steps"),
            }
        )

        # Standardize for JSON delivery
        data = sanitize_json_payload(data)

        envelope_user_id = user_id or (str(task.user_id) if getattr(task, "user_id", None) else None)
        await publish_event(EventEnvelope(
            event_type=EventType.TASK_STATE,
            data=data,
            session_id=str(task.session_id),
            user_id=envelope_user_id,
        ))
    except Exception as e:
        logger.error(f"Failed to publish task state for task {task.id}: {e}")



async def publish_asset_state(
    asset: Asset,
    override_data: Optional[Dict[str, Any]] = None,
) -> None:
    """Standardized way to publish an asset update to the UI."""
    try:
        if not asset.session_id:
            return

        data = {
            "id": str(asset.id),
            "asset_id": str(asset.id),
            "name": asset.name,
            "status": asset.status,
            "blocking_issues": asset.blocking_issues,
            "kind": asset.kind,
            "metadata": asset.metadata_,
            "asset_role": asset.asset_role,
            "updated_at": asset.updated_at.isoformat() if asset.updated_at else None,
        }

        if override_data:
            data.update(override_data)

        data = sanitize_json_payload(data)

        await publish_event(EventEnvelope(
            event_type=EventType.ASSET_UPDATED,
            data=data,
            session_id=str(asset.session_id),
            user_id=str(asset.user_id),
        ))
        logger.debug(f"Published ASSET_UPDATED for {asset.id} (status={asset.status})")
    except Exception as e:
        logger.error(f"Failed to publish asset state for asset {asset.id}: {e}")
