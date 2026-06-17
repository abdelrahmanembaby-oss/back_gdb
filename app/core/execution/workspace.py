"""Workspace resolution helpers for execution backends."""

from __future__ import annotations

from pathlib import Path

from app.models.task import TaskExecutor
from app.utils.files import BASE_DIR

BATCH_SSD_ROOT = Path("/mnt/disks/ssd0")


def resolve_task_workspace_path(
    *,
    session_id: str,
    task_id: str,
    executor_type: TaskExecutor | str,
    ssd_count: int = 0,
    batch_ssd_root: Path | None = None,
) -> Path:
    """Return the canonical workspace path for a task.

    Batch jobs with local SSDs get their task workspace rooted on the SSD mount;
    all other executors use the standard task workspace root.
    """
    executor_value = executor_type.value if isinstance(executor_type, TaskExecutor) else str(executor_type)
    root = (batch_ssd_root or BATCH_SSD_ROOT) if executor_value == TaskExecutor.BATCH.value and int(ssd_count or 0) > 0 else BASE_DIR
    return Path(root).resolve() / session_id / "tasks" / str(task_id)
