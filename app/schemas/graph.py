from typing import Annotated, Optional, List
from uuid import UUID
from pydantic import BaseModel, Field, field_validator
from langgraph.graph.message import add_messages


class GraphState(BaseModel):
    """State definition for the LangGraph Agent/Workflow.

    session_id is stored as str to survive PostgreSQL checkpoint round-trips.
    asyncpg returns UUID columns as asyncpg.pgproto.pgproto.UUID, which is not
    a Python str — keeping it as str avoids downstream .replace() crashes.
    user_id is coerced to Python uuid.UUID so downstream code can use it as UUID.
    """

    messages: Annotated[list, add_messages] = Field(
        default_factory=list, description="The messages in the conversation"
    )
    session_id: str = Field(..., description="The unique identifier for the conversation session")
    user_id: Optional[UUID] = Field(default=None, description="The user ID associated with this session")
    files: str = Field(..., description="The filenames in the session workspace")
    selected_model: Optional[str] = Field(
        default=None,
        description="The router-selected model for this turn (format: provider:model)",
    )
    is_manual_invocation: Optional[bool] = Field(
        default=False, description="True if the agent was triggered without user input"
    )
    task_scheduled: Optional[bool] = Field(default=False, description="True if a background task was scheduled")

    @field_validator("session_id", mode="before")
    @classmethod
    def coerce_session_id(cls, v) -> str:
        return str(v)

    @field_validator("user_id", mode="before")
    @classmethod
    def coerce_user_id(cls, v):
        if v is None:
            return None
        if isinstance(v, UUID):
            return v
        return UUID(str(v))
