from fastapi import APIRouter, Depends, Body
from typing import Optional, List, Any
from app.models.user import User
from app.utils.auth import require_role
from app.schemas.dev import SystemConfigResponse

router = APIRouter()


@router.get("/configs", response_model=List[SystemConfigResponse])
async def list_system_configs(
    category: Optional[str] = None,
    user: User = Depends(require_role("super_admin")),
):
    """List all dynamic system configurations."""
    from app.services.config_service import config_service

    return await config_service.list_configs(category=category)


@router.patch("/configs/{key}")
async def update_system_config(
    key: str,
    value: Any = Body(...),
    category: str = Body("general"),
    description: str = Body(""),
    user: User = Depends(require_role("super_admin")),
):
    """Update a specific system configuration value."""
    from app.services.config_service import config_service

    await config_service.set_async(key, value, category=category, description=description)
    return {"message": f"Configuration '{key}' updated successfully"}
