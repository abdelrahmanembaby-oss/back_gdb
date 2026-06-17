from typing import List, Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile, status, Depends

from app.core.limiter import get_dynamic_default_limit, limiter
from app.models.support_request import SupportRequest
from app.schemas.support_request import SupportRequestResponse
from app.services.database import database_service
from app.services.support_request_service import support_request_service
from app.api.v1.auth import get_current_user
from app.models.user import User

router = APIRouter(
    prefix="",
    tags=["support-requests"],
)


@router.post("", response_model=SupportRequestResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit(get_dynamic_default_limit)
async def submit_support_request(
    request: Request,
    category: str = Form(...),
    priority: Optional[str] = Form(None),
    subject: str = Form(...),
    message: str = Form(...),
    source: Optional[str] = Form("griidai"),
    attachments: Optional[List[UploadFile]] = File(None),
    current_user: User = Depends(get_current_user),
):
    first_name = (current_user.first_name or "").strip()
    last_name = (current_user.last_name or "").strip()
    full_name = f"{first_name} {last_name}".strip()
    email = (current_user.email or "").strip()
    category = category.strip()
    subject = subject.strip()
    message = message.strip()
    source = source.strip() if source else "help-center"
    priority = priority.strip() if priority else None

    
    if not category:
        raise HTTPException(status_code=400, detail="Category is required")
    if not subject:
        raise HTTPException(status_code=400, detail="Subject is required")
    if not message:
        raise HTTPException(status_code=400, detail="Message is required")

    async with database_service.get_session_maker() as session:
        ticket_id = await support_request_service.generate_ticket_id(session)

        support_request = SupportRequest(
            ticket_id=ticket_id,
            full_name=full_name,
            email=email,
            category=category,
            priority=priority,
            subject=subject,
            message=message,
            source=source,
            status="new",
        )

        session.add(support_request)
        await session.commit()
        await session.refresh(support_request)

    await support_request_service.send_support_request_emails(
        support_request=support_request,
        attachments=attachments or [],
    )

    return support_request