from typing import Optional
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field, field_validator


class SupportRequestCreate(BaseModel):
    full_name: str = Field(..., min_length=2, max_length=255)
    email: EmailStr
    category: str = Field(..., min_length=2, max_length=100)
    priority: Optional[str] = Field(None, max_length=50)
    subject: str = Field(..., min_length=3, max_length=500)
    message: str = Field(..., min_length=5, max_length=5000)
    source: Optional[str] = Field(default="help-center", max_length=100)

    @field_validator("full_name", "category", "subject", "message", mode="before")
    @classmethod
    def strip_string_fields(cls, value):
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("message")
    @classmethod
    def validate_message(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Message cannot be empty")
        return value.strip()


class SupportRequestResponse(BaseModel):
    id: UUID
    ticket_id: str
    full_name: str
    email: EmailStr
    category: str
    priority: Optional[str] = None
    subject: str
    message: str
    status: str
    source: Optional[str] = None

    class Config:
        from_attributes = True