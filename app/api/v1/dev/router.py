from fastapi import APIRouter
from app.api.v1.dev.tools import router as tools_router
from app.api.v1.dev.code import router as code_router
from app.api.v1.dev.infrastructure import router as infrastructure_router

router = APIRouter()

router.include_router(tools_router, tags=["tools"])
router.include_router(code_router, tags=["code"])
router.include_router(infrastructure_router, prefix="/internal", tags=["infrastructure"])
