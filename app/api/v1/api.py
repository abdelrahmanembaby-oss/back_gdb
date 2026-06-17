"""API v1 router configuration.

This module sets up the main API router and includes all sub-routers for different
endpoints like authentication and chatbot functionality.
"""

from fastapi import APIRouter

from app.api.v1.auth import router as auth_router
from app.api.v1.agent import router as agent_router
from app.api.v1.files import router as files_router
from app.api.v1.visualizations import router as visualizations_router
from app.api.v1.session import router as session_router
from app.api.v1.tasks import router as tasks_router
from app.api.v1.dev.router import router as dev_router
from app.api.v1.uploads import router as uploads_router
from app.api.v1.metrics import router as metrics_router
from app.api.v1.referrals import router as referrals_router
from app.api.v1.config import router as config_router
from app.api.v1.admin.users import router as admin_users_router
from app.api.v1.admin.configs import router as admin_configs_router
from app.api.v1.admin.reports import router as admin_reports_router
from app.api.v1.admin.jobs import router as admin_jobs_router
from app.api.v1.admin.onboarding import router as admin_onboarding_router
from app.api.v1.admin.dependencies import router as admin_dependencies_router
from app.api.v1.sse import router as sse_router
from app.api.v1.feedback import router as feedback_router
from app.api.v1.support_requests import router as support_requests_router
from app.api.v1.exports import router as exports_router
from app.api.v1.imagery import router as imagery_router

from app.api.v1.vector_layers import router as vector_layers_router
from app.api.v1.gcs_files import router as gcs_files_router
from app.api.v1.osm_ingest import router as osm_ingest_router
from app.api.v1.overture import router as overture_router
from app.schemas.general import HealthResponse
from fastapi import Request

from app.core.config import settings
from app.core.logging import logger

api_router = APIRouter()

# Include routers
api_router.include_router(auth_router, prefix="/auth", tags=["auth"])
api_router.include_router(session_router, prefix="/session", tags=["session"])
api_router.include_router(agent_router, prefix="/agent", tags=["agent"])
api_router.include_router(files_router, prefix="/files", tags=["files"])
api_router.include_router(uploads_router, prefix="/uploads", tags=["uploads"])
api_router.include_router(visualizations_router, prefix="/visualizations", tags=["visualizations"])
api_router.include_router(tasks_router, prefix="/tasks", tags=["tasks"])
api_router.include_router(dev_router, prefix="/dev", tags=["dev"])
api_router.include_router(admin_configs_router, prefix="/admin", tags=["admin"])
api_router.include_router(admin_reports_router, prefix="/admin", tags=["admin"])
api_router.include_router(admin_jobs_router, prefix="/admin", tags=["admin"])
api_router.include_router(admin_onboarding_router, prefix="/admin", tags=["admin"])
api_router.include_router(admin_dependencies_router, prefix="/admin/dependencies", tags=["admin"])
api_router.include_router(metrics_router, prefix="/metrics", tags=["metrics"])
api_router.include_router(referrals_router, prefix="/referrals", tags=["referrals"])
api_router.include_router(config_router, prefix="/config", tags=["config"])
api_router.include_router(admin_users_router, prefix="/admin", tags=["admin"])
api_router.include_router(sse_router, prefix="/sse", tags=["sse"])
api_router.include_router(feedback_router, prefix="/feedback", tags=["feedback"])
api_router.include_router(support_requests_router, prefix="/support-requests", tags=["support-requests"])
api_router.include_router(exports_router, prefix="/exports", tags=["exports"])

# GIS Features Routers
api_router.include_router(imagery_router, tags=["imagery"])

api_router.include_router(vector_layers_router, tags=["vector-layers"])
api_router.include_router(gcs_files_router, tags=["gcs"])
api_router.include_router(osm_ingest_router, tags=["osm"])
api_router.include_router(overture_router, tags=["overture"])


@api_router.get("/health", response_model=HealthResponse)
async def health_check(request: Request):
    """Liveness health check — confirms the process is alive."""
    return HealthResponse(
        status="healthy",
        version=settings.app.version,
        database="ok",
    )
