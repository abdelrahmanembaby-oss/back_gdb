import re

from typing import Optional
from uuid import UUID
from pydantic import (
    BaseModel,
    Field,
    field_validator,
)


class AutoNameSessionRequest(BaseModel):
    """Request model for auto session creation.

    Attributes:
        prompt: Prompt used to generate a session name
    """

    prompt: Optional[str] = Field(None, description="Prompt to generate a session name")


class SessionResponse(BaseModel):
    """Response model for session creation.

    Attributes:
        session_id: The unique identifier for the chat session (UUIDv7)
        name: Name of the session (defaults to empty string)
    """

    session_id: UUID = Field(..., description="The unique identifier for the chat session")
    name: str = Field(default="", description="Name of the session", max_length=100)

    @field_validator("name")
    @classmethod
    def sanitize_name(cls, v: str) -> str:
        """Sanitize the session name.

        Args:
            v: The name to sanitize

        Returns:
            str: The sanitized name
        """
        # Remove any potentially harmful characters
        sanitized = re.sub(r'[<>{}[\]()\'"`]', "", v)
        return sanitized


class DeleteSessionResponse(BaseModel):
    """Response model for deleting a single session.

    Attributes:
        message: Success message indicating the session was deleted.
    """

    message: str = Field(..., description="Success message")


class SessionExistsResponse(BaseModel):
    """Response model for checking if a session exists and is owned by the user.

    Attributes:
        session_id: The session ID being checked (UUIDv7)
        exists: Whether the session exists
        owned: Whether the session is owned by the authenticated user
    """

    session_id: UUID = Field(..., description="The session ID being checked")
    exists: bool = Field(..., description="Whether the session exists")
    owned: bool = Field(..., description="Whether the session is owned by the authenticated user")
