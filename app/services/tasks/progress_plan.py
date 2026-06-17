"""Helpers for task step-plan metadata shown in the running task UI."""

from __future__ import annotations

from typing import Any, Dict


def _coerce_non_negative_int(value: Any) -> int | None:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


def resolve_task_display_name(task_details: Dict[str, Any] | None, *, task_name: str | None = None) -> str:
    """Return the display label already stored for a task."""
    details = task_details or {}
    if isinstance(details, dict):
        for key in ("tool_display_name", "display_name"):
            label = details.get(key)
            if isinstance(label, str) and label.strip():
                return label.strip()
    return (task_name or "").strip()


def normalize_task_plan(
    plan: Dict[str, Any] | None,
    *,
    task_name: str | None = None,
    task_details: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    """Normalize task-plan metadata without inventing defaults."""
    merged: Dict[str, Any] = {}
    raw = plan or {}

    total_steps = raw.get("total_steps")
    if total_steps is not None:
        steps = _coerce_non_negative_int(total_steps)
        if steps is not None:
            merged["total_steps"] = max(1, steps)

    current_step_id = raw.get("current_step_id")
    if isinstance(current_step_id, str) and current_step_id.strip():
        merged["current_step_id"] = current_step_id.strip()

    step_titles = raw.get("step_titles")
    if isinstance(step_titles, list):
        merged["step_titles"] = [str(title) for title in step_titles if str(title).strip()]

    return merged


def build_task_runtime_metadata(
    *,
    task_name: str | None = None,
    task_details: Dict[str, Any] | None = None,
    plan: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    """Build the display metadata returned to the running-task UI."""
    resolved_plan = normalize_task_plan(plan, task_name=task_name, task_details=task_details)
    resolved_plan["display_name"] = resolve_task_display_name(task_details, task_name=task_name)
    return resolved_plan
