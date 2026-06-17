from typing import Dict, Any

# Side-effect imports — each module registers its tools into INTERNAL_TOOL_STORE via @internal_tool
from . import gis as gis, discovery as discovery  # noqa: F401
from app.core.gis import tasks as tasks  # noqa: F401 — registers preprocess_asset
from app.core.gis import export_tasks as export_tasks  # noqa: F401 — registers export_asset
from app.core.agents.tools.base import INTERNAL_TOOL_STORE


def get_internal_tool_by_name(name: str) -> Dict[str, Any] | None:
    """Retrieve the metadata entry for an internal tool by name."""
    return INTERNAL_TOOL_STORE.get(name)


def get_all_internal_tools() -> Dict[str, Dict[str, Any]]:
    """Get the full dictionary of registered internal tools."""
    return INTERNAL_TOOL_STORE
