from fastapi import APIRouter, HTTPException, Request, Body
from sqlalchemy import select
from uuid import UUID
import hmac
import logging

from app.models.tool import Tool
from app.core.config import settings
from app.services.database import database_service

logger = logging.getLogger(__name__)
router = APIRouter()

@router.post("/db-proxy")
async def internal_db_proxy(
    request: Request,
    payload: dict = Body(...),
):
    """DB Proxy for workers."""
    token = request.headers.get("X-Internal-Token")
    if not token or not hmac.compare_digest(token, settings.auth.internal_task_update_token):
        raise HTTPException(status_code=401, detail="Unauthorized")

    method_name, args, kwargs = payload.get("method"), payload.get("args", []), payload.get("kwargs", {})
    ALLOWED_METHODS = [
        "get_asset", "update_asset", "create_asset", "get_user", "get_session",
        "get_task", "update_task", "get_session_tasks", "create_task",
        "get_user_roles", "get_role_by_name", "create_map_config",
        "get_tool_by_name", "resolve_asset_sql_for_tool", "get_session_asset_runtime_record",
        "get_map_config", "update_map_config"
    ]
    if method_name not in ALLOWED_METHODS:
        raise HTTPException(status_code=403, detail="Forbidden method")

    try:
        method = getattr(database_service, method_name)
        import inspect
        result = await method(*args, **kwargs) if inspect.iscoroutinefunction(method) else method(*args, **kwargs)
        from app.utils.serialization import sanitize_json_payload
        return sanitize_json_payload({"result": result})
    except Exception as e:
        logger.error(f"Internal DB Proxy failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error")


@router.post("/tool-call")
async def internal_tool_call(
    request: Request,
    payload: dict = Body(...),
):
    """Internal tool dispatcher."""
    token = request.headers.get("X-Internal-Token")
    if not token or not hmac.compare_digest(token, settings.auth.internal_task_update_token):
        raise HTTPException(status_code=401, detail="Unauthorized")

    tool_name = payload.get("tool_name")
    if not tool_name:
        raise HTTPException(status_code=400, detail="Missing tool_name")

    try:
        from app.core.execution.dispatcher import TaskDispatcher
        task = await TaskDispatcher.dispatch(
            session_id=payload.get("session_id"), 
            name=tool_name, 
            job_name=payload.get("job_name"),
            args=payload.get("args", {}), 
            parent_task_id=payload.get("parent_task_id"),
            toolcall_id=payload.get("toolcall_id"), 
            is_background=True,
        )
        return {"task_id": task.id, "status": task.status}
    except Exception as e:
        logger.error(f"Internal Tool Call failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error")


@router.get("/tool-spec/{tool_name}")
async def get_internal_tool_spec(
    tool_name: str,
    request: Request,
):
    """Fetch tool code."""
    token = request.headers.get("X-Internal-Token")
    if not token or not hmac.compare_digest(token, settings.auth.internal_task_update_token):
        raise HTTPException(status_code=401, detail="Unauthorized")

    async with database_service.get_session_maker() as db:
        stmt = select(Tool).where(Tool.name == tool_name)
        res = await db.execute(stmt)
        tool = res.scalars().first()

    if not tool or not tool.code:
        raise HTTPException(status_code=404, detail="Tool not found")
    return {"code": tool.code, "function_name": tool.function_name}


@router.get("/tool-result/{task_id}")
async def get_internal_tool_result(
    task_id: UUID,
    request: Request,
):
    """Poll task result."""
    token = request.headers.get("X-Internal-Token")
    if not token or not hmac.compare_digest(token, settings.auth.internal_task_update_token):
        raise HTTPException(status_code=401, detail="Unauthorized")

    task = await database_service.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"task_id": task.id, "status": task.status, "result": task.result}
