from fastapi import APIRouter, Query, HTTPException, Depends
from sqlalchemy import select, func, or_
from typing import Optional
from uuid import UUID
from starlette.concurrency import run_in_threadpool

from app.models.python_code import PythonCode, PythonCodeType
from app.models.user import User
from app.utils.auth import require_role
from app.schemas.dev import (
    PythonCodeResponse,
    PythonCodeRequest,
    FormatCodeRequest,
    FormatCodeResponse,
    LLMModelResponse,
)
from app.schemas.general import PaginatedResponse
from app.services.database import database_service

router = APIRouter()


def _display_name(model_value: str) -> str:
    provider, _, model = model_value.partition(":")
    if provider == "openai":
        return f"OpenAI {model}"
    if provider == "google_genai":
        return f"Google {model}"
    return model_value


@router.get("/llm-models", response_model=list[LLMModelResponse])
async def get_llm_models(user: User = Depends(require_role("admin", "super_admin", "developer"))):
    """Return the admin-visible model list for usage filtering."""
    from app.core.agents.router import OPENAI_MODEL_MAP, GEMINI_MODEL_MAP
    from app.services.config_service import config_service

    default_model = await config_service.get_async("ai.default_model")
    seen: set[str] = set()
    values: list[str] = []
    for model in list(OPENAI_MODEL_MAP.values()) + list(GEMINI_MODEL_MAP.values()):
        if model not in seen:
            seen.add(model)
            values.append(model)

    return [
        LLMModelResponse(
            value=model,
            display=_display_name(model),
            isLocal=False,
            disabled=False,
            internalOnly=False,
            isDefault=(model == default_model),
        )
        for model in values
    ]

@router.get("/python-codes", response_model=PaginatedResponse[PythonCodeResponse])
async def get_python_codes(
    type: PythonCodeType = Query(..., description="Filter by 'tool' or 'workflow'"),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    q: Optional[str] = Query(None, description="Search by description or code content"),
    user: User = Depends(require_role("admin", "super_admin", "developer")),
):
    """Fetch paginated Python codes filtered by type."""
    offset = (page - 1) * page_size

    async with database_service.get_session_maker() as session:
        query = select(PythonCode).where(PythonCode.type == type)
        count_query = select(func.count(PythonCode.id)).where(PythonCode.type == type)

        if q:
            pattern = f"%{q.strip().lower()}%"
            search_filter = or_(
                func.lower(PythonCode.description).like(pattern),
                func.lower(PythonCode.code).like(pattern),
            )
            query = query.where(search_filter)
            count_query = count_query.where(search_filter)

        query = query.order_by(PythonCode.created_at.desc()).offset(offset).limit(page_size)

        result = await session.execute(query)
        items = result.scalars().all()

        total_result = await session.execute(count_query)
        total = total_result.scalar_one()

    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.post("/python-codes", response_model=PythonCodeResponse)
async def create_python_code(
    payload: PythonCodeRequest, user: User = Depends(require_role("admin", "super_admin", "developer"))
):
    try:
        code_type = PythonCodeType(payload.type.lower())
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid type '{payload.type}'. Must be 'tool' or 'workflow'")

    async with database_service.get_session_maker() as session:
        existing_stmt = select(PythonCode).where(PythonCode.toolcall_id == payload.toolcall_id).where(PythonCode.type == code_type)
        existing_result = await session.execute(existing_stmt)
        existing = existing_result.scalars().first()

        if existing:
            raise HTTPException(
                status_code=400, detail=f"{code_type.value.capitalize()} code for this tool call already exists"
            )

        code_entry = PythonCode(
            code=payload.code,
            description=payload.description,
            toolcall_id=payload.toolcall_id,
            type=code_type,
        )
        session.add(code_entry)
        await session.commit()
        await session.refresh(code_entry)

        return code_entry


@router.delete("/python-codes/{code_id}")
async def delete_python_code(code_id: str, user: User = Depends(require_role("admin", "super_admin"))):
    """Delete a Python code by ID."""
    async with database_service.get_session_maker() as session:
        code_entry = await session.get(PythonCode, UUID(code_id))
        if not code_entry:
            raise HTTPException(status_code=404, detail=f"Python code with id '{code_id}' not found")

        await session.delete(code_entry)
        await session.commit()

        return {"message": f"Python code '{code_id}' deleted successfully"}


@router.post("/format-code", response_model=FormatCodeResponse)
async def format_code(
    payload: FormatCodeRequest,
    user: User = Depends(require_role("admin", "super_admin", "developer")),
):
    """Format Python code."""
    try:
        import black
    except ImportError:
        raise HTTPException(status_code=503, detail="Black not available")
    try:
        formatted = await run_in_threadpool(black.format_str, payload.code, mode=black.Mode(line_length=119))
        return FormatCodeResponse(formatted_code=formatted)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
