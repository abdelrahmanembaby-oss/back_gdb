from .background import *
from .gdb import *
import app.core.agents.tools.internal.gis.overture_ui  # noqa: F401 — Register UI ingest tool
import app.core.agents.tools.internal.gis.imagery_ui  # noqa: F401 — Register Imagery UI ingest tool
try:
    from .inline import *
except (ImportError, ValueError) as e:
    # This happens in Cloud Run where POSTGRES_URL is missing.
    # We log a warning but don't crash, because the worker only needs background tools.
    import logging
    logging.getLogger("app").warning(f"GIS Inline tools not loaded (Postgres not available): {e}")
