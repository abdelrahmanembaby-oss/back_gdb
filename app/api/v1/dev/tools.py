from fastapi import APIRouter, Query, HTTPException, Request, Depends, Body
from sqlalchemy import select, func, or_
from typing import Optional, List
import uuid
from uuid import UUID
from datetime import datetime, timezone
import logging
import anyio

from app.models.tool import Tool, ToolType, ToolStatus
from app.core.tool_registry import extract_schema_from_code
from app.core.execution.utils import validate_dynamic_tool_code
from app.models.user import User
from app.utils.auth import require_role
from app.schemas.dev import (
    ToolCreateRequest,
    ToolUpdateRequest,
    ToolResponse,
    ToolGenerationRequest,
    ToolGenerationResponse,
)
from app.schemas.general import PaginatedResponse
from app.services.database import database_service
from app.services.agent_service import get_agent
from app.core.redis import get_redis_client

logger = logging.getLogger(__name__)
router = APIRouter()

async def _broadcast_tool_revision() -> None:
    """Refresh the local agent's tool list and notify all workers of the change."""
    await get_agent().refresh_tools()
    try:
        redis = get_redis_client(async_mode=True)
        keys = await redis.keys("tool_spec:*")
        if keys:
            await redis.delete(*keys)
            logger.info(f"Cache: Cleared {len(keys)} tool specs from Redis.")
    except Exception as e:
        logger.error(f"Failed to broadcast tool update: {e}")



@router.get("/tool", response_model=PaginatedResponse[ToolResponse])
async def get_tools(
    page: Optional[int] = Query(None, ge=1),
    page_size: Optional[int] = Query(None, ge=1, le=100),
    type: Optional[ToolType] = Query(None),
    visibility: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
):
    """Fetch tools."""
    offset = ((page or 1) - 1) * (page_size or 100)

    async with database_service.get_session_maker() as session:
        query = select(Tool).where(Tool.deleted_at.is_(None))
        filters = []

        if type:
            filters.append(Tool.type == type)
        if visibility:
            filters.append(Tool.visibility == visibility)
        if source:
            filters.append(Tool.source == source)
        if q:
            pattern = f"%{q.strip().lower()}%"
            filters.append(
                or_(
                    func.lower(Tool.name).like(pattern),
                    func.lower(Tool.display_name).like(pattern),
                )
            )

        if filters:
            query = query.where(*filters)

        query = query.order_by(Tool.display_name)

        if page is not None and page_size is not None:
            query = query.offset(offset).limit(page_size)

        result = await session.execute(query)
        db_items = result.scalars().all()

        count_query = select(func.count(Tool.id)).where(Tool.deleted_at.is_(None))
        if filters:
            count_query = count_query.where(*filters)
        total_result = await session.execute(count_query)
        total = total_result.scalar_one()

        items = [ToolResponse.model_validate(t) for t in db_items]

    return {
        "items": items,
        "total": total,
        "page": page or 1,
        "page_size": page_size or total,
    }


@router.post("/tool", response_model=ToolResponse)
async def create_tool(
    payload: ToolCreateRequest, user: User = Depends(require_role("admin", "super_admin", "developer"))
):
    """Create a new dynamic tool."""
    if payload.code:
        def _validate_tool_code_sync():
            validate_dynamic_tool_code(payload.code, payload.name)
            extract_schema_from_code(payload.code, payload.function_name or "main", payload.name)

        try:
            # 🚀 Offload CPU-bound validation to threadpool
            await anyio.to_thread.run_sync(_validate_tool_code_sync)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Code validation failed: {str(e)}")

    async with database_service.get_session_maker() as session:
        tool_entry = Tool(
            name=payload.name,
            display_name=payload.display_name,
            type=payload.type,
            description=payload.description,
            code=payload.code,
            function_name=payload.function_name,
            is_background=payload.is_background,
            is_active=payload.is_active,
            visibility=payload.visibility,
            source="database", # Manually created tools are always dynamic
            status=payload.status,
        )
        session.add(tool_entry)
        await session.commit()
        await session.refresh(tool_entry)

        await _broadcast_tool_revision()
        return tool_entry


@router.put("/tool/{tool_id}", response_model=ToolResponse)
async def update_tool(
    tool_id: str, payload: ToolUpdateRequest, user: User = Depends(require_role("admin", "super_admin", "developer"))
):
    """Update a tool by ID."""
    if payload.code:
        def _validate_tool_code_sync():
            tool_name = payload.name or "updated_tool"
            validate_dynamic_tool_code(payload.code, tool_name)
            extract_schema_from_code(payload.code, payload.function_name or "main", tool_name)

        try:
            # 🚀 Offload CPU-bound validation to threadpool
            await anyio.to_thread.run_sync(_validate_tool_code_sync)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Code validation failed: {str(e)}")

    async with database_service.get_session_maker() as session:
        tool = await session.get(Tool, UUID(tool_id))
        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool with id '{tool_id}' not found")

        if payload.name is not None:
            tool.name = payload.name
        if payload.display_name is not None:
            tool.display_name = payload.display_name
        if payload.type is not None:
            tool.type = payload.type
        if payload.description is not None:
            tool.description = payload.description
        if payload.code is not None:
            tool.code = payload.code
        if payload.function_name is not None:
            tool.function_name = payload.function_name
        if payload.is_background is not None:
            tool.is_background = payload.is_background
        if payload.is_active is not None:
            tool.is_active = payload.is_active
        if payload.visibility is not None:
            tool.visibility = payload.visibility
        # source remains unchanged for updates
        if payload.status is not None:
            tool.status = payload.status

        session.add(tool)
        await session.commit()
        await session.refresh(tool)

        await _broadcast_tool_revision()
        return tool


@router.delete("/tool/{tool_id}")
async def delete_tool(tool_id: str, user: User = Depends(require_role("admin", "super_admin", "developer"))):
    """Delete a tool by ID."""
    async with database_service.get_session_maker() as session:
        tool = await session.get(Tool, UUID(tool_id))
        if not tool or tool.deleted_at is not None:
            raise HTTPException(status_code=404, detail=f"Tool with id '{tool_id}' not found")

        tool.deleted_at = datetime.now(timezone.utc)
        session.add(tool)
        await session.commit()

        await _broadcast_tool_revision()
        return {"message": f"Tool '{tool_id}' deleted successfully"}


@router.post("/generate-tool", response_model=ToolGenerationResponse)
async def generate_langchain_tool(
    request: Request,
    payload: ToolGenerationRequest,
    user: User = Depends(require_role("admin", "super_admin", "developer")),
):
    """Generate tool code."""
    thread_id = payload.thread_id or str(uuid.uuid4())
    agent = getattr(request.app.state, "tool_generation_agent", None)
    if agent is None:
        from app.core.agents import tool_generation_agent as tool_generation_agent_module
        agent = tool_generation_agent_module.ToolGenerationAgent()
        if hasattr(agent, "startup"): await agent.startup()
        request.app.state.tool_generation_agent = agent

    result_obj = await agent.generate_tool(
        user_prompt=payload.user_prompt, thread_id=thread_id, user_id=user.id, temperature=payload.temperature,
    )
    return ToolGenerationResponse(result=result_obj, thread_id=thread_id)
