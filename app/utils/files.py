from typing import List, Optional
from pathlib import Path
import shutil
import os


def get_project_root(marker="pyproject.toml"):
    path = Path(__file__).resolve()
    for parent in path.parents:
        if (parent / marker).exists():
            return parent
    return path.parent


ROOT_DIR = get_project_root()
# Respect GRIIDAI_WORKSPACE environment variable (used for Local SSD mounting in Batch)
_workspace_env = os.environ.get("GRIIDAI_WORKSPACE")
if _workspace_env:
    BASE_DIR = Path(_workspace_env).resolve()
else:
    BASE_DIR = (ROOT_DIR / "workspace").resolve()

BASE_DIR.mkdir(parents=True, exist_ok=True)


def extract_canonical_basename(filenames: List[str]) -> str:
    if not filenames:
        return ""
    stems = [Path(f).stem for f in filenames]
    first_stem = stems[0]
    for stem in stems[1:]:
        if stem.lower() != first_stem.lower():
            return ""
    return first_stem


def get_session_dir(session_id: str) -> Path:
    return get_task_dir_at_root(BASE_DIR, session_id, None)


def get_task_dir_at_root(base_dir: Path, session_id: str, task_id: Optional[str]) -> Path:
    """Return a task workspace rooted at an arbitrary base directory."""
    root = Path(base_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)

    session_dir = root / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "_tmp").mkdir(exist_ok=True)
    (session_dir / "_internal_tmp").mkdir(exist_ok=True)

    if task_id is None:
        return session_dir

    task_dir = session_dir / "tasks" / str(task_id)
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "_tmp").mkdir(exist_ok=True)
    (task_dir / "_internal_tmp").mkdir(exist_ok=True)
    return task_dir


def get_task_dir(session_id: str, task_id: str) -> Path:
    """Return a task-scoped workspace nested under the session directory."""
    return get_task_dir_at_root(BASE_DIR, session_id, task_id)


def get_current_workspace(session_id: Optional[str] = None, task_id: Optional[str] = None) -> Path:
    """Return the active runtime workspace when available, else fall back safely.

    Execution workers should use this instead of writing directly into the
    session root so parallel tasks do not collide.
    """
    try:
        from app.sdk._state import _context_var

        state = _context_var.get()
    except Exception:
        state = None

    workspace_path = getattr(state, "workspace_path", None) if state else None
    if workspace_path:
        workspace = Path(workspace_path).resolve()
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / "_tmp").mkdir(exist_ok=True)
        (workspace / "_internal_tmp").mkdir(exist_ok=True)
        return workspace

    if session_id and task_id:
        return get_task_dir(session_id, task_id)
    if session_id:
        return get_session_dir(session_id)

    workspace = BASE_DIR.resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


def delete_session_folder(session_id: str) -> None:
    """Delete a session's local storage folder.

    Args:
        session_id: Session ID to delete

    Note:
        This only deletes the local folder. Cloud storage cleanup
        is handled separately by the maintenance task.
    """
    session_path = BASE_DIR / session_id
    if session_path.exists() and session_path.is_dir():
        shutil.rmtree(session_path, ignore_errors=True)



def asset_gcs_path(session_id: str, asset_id: str, file_format: str, extension: Optional[str] = None) -> str:
    """Return the canonical GCS key for an asset file: sessions/{session_id}/assets/{asset_id}.{ext}"""
    from app.utils.file_handling import get_storage_extension_for_format

    ext = extension if extension else get_storage_extension_for_format(file_format)
    if ext and ext.startswith("."):
        ext = ext[1:]

    return f"sessions/{session_id}/assets/{asset_id}.{ext}"


def get_shapefile_components(parent_dir: Path, stem: str) -> List[Path]:
    """Get all physical files that are part of a shapefile using FORMAT_REGISTRY.

    Args:
        parent_dir: Directory containing the shapefile
        stem: Base name without extension (e.g., "roads" for "roads.shp")

    Returns:
        List of Path objects for all related files (.shp, .shx, .dbf, .prj, etc.)
    """
    from app.constants.formats import FORMAT_REGISTRY

    # Get shapefile rule from FORMAT_REGISTRY
    rule = FORMAT_REGISTRY.get("shapefile")
    if not rule:
        # Fallback: just return the .shp file itself
        shp_file = parent_dir / f"{stem}.shp"
        return [shp_file] if shp_file.exists() else []

    # Build list of all possible extensions from the rule
    all_exts = [rule.primary_extension] + rule.required_extensions + rule.optional_extensions
    components = []

    for ext in all_exts:
        file_path = parent_dir / f"{stem}{ext}"
        if file_path.exists():
            components.append(file_path)

    return components
