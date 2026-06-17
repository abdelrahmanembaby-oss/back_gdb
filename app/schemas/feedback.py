from enum import Enum
from typing import Optional
from uuid import UUID

from pydantic import BaseModel, Field, field_validator


class FeedbackType(str, Enum):
    IDEA_SUGGESTION = "Idea/Suggestion"
    UI_UX = "UI/UX"
    BUG_MINOR = "Bug (Minor)"
    PRAISE = "Praise"


class FeedbackCreate(BaseModel):
    rating: int = Field(..., ge=1, le=5)
    feedback_type: FeedbackType
    message: str = Field(..., min_length=5, max_length=5000)
    stay_in_touch: bool = False

    @field_validator("message")
    @classmethod
    def validate_message(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Feedback message cannot be empty")
        return value


class FeedbackResponse(BaseModel):
    id: UUID
    user_id: Optional[UUID] = None
    user_name: str
    user_email: str
    rating: int
    feedback_type: str
    message: str
    stay_in_touch: bool
    status: str
    sentiment_bucket: Optional[str] = None

    class Config:
        from_attributes = True