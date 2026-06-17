from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.api.v1.auth import get_current_user
from app.core.limiter import limiter, get_dynamic_default_limit
from app.models.feedback import Feedback
from app.models.user import User
from app.schemas.feedback import FeedbackCreate, FeedbackResponse
from app.services.database import database_service
from app.services.feedback_service import feedback_service

router = APIRouter()


@router.post("", response_model=FeedbackResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit(get_dynamic_default_limit)
async def submit_feedback(
    request: Request,
    payload: FeedbackCreate,
    user: User = Depends(get_current_user),
):
    if not user.email:
        raise HTTPException(status_code=400, detail="Authenticated user email is missing")

    async with database_service.get_session_maker() as session:
        feedback = Feedback(
            user_id=user.id,
            user_name=feedback_service.build_user_name(user.first_name, user.last_name, user.email),
            user_email=user.email,
            rating=payload.rating,
            feedback_type=payload.feedback_type.value,
            message=payload.message.strip(),
            stay_in_touch=payload.stay_in_touch,
            status="new",
            sentiment_bucket=feedback_service.get_sentiment_bucket(payload.rating),
        )

        session.add(feedback)
        await session.commit()
        await session.refresh(feedback)

    await feedback_service.send_feedback_emails(feedback)

    return feedback
