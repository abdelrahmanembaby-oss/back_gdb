from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field


class EventType(str, Enum):
    # Task and system events
    TASK_STATE = "TASK_STATE"
    ASSET_UPDATED = "ASSET_UPDATED"
    STORAGE_UPDATED = "STORAGE_UPDATED"
    SESSION_DELETED = "SESSION_DELETED"
    AGENT_TASK_COMPLETED = "AGENT_TASK_COMPLETED"
    AGENT_RESUME_STARTED = "AGENT_RESUME_STARTED"
    AGENT_VISIBLE_RESPONSE_STARTED = "AGENT_VISIBLE_RESPONSE_STARTED"
    STREAM_ABORTED = "STREAM_ABORTED"
    CONNECTED = "CONNECTED"
    STREAM_ERROR = "STREAM_ERROR"
    STREAM_RESTORED = "STREAM_RESTORED"

    # Agent streaming events
    CHAT_MODEL_STREAM = "on_chat_model_stream"
    TOOL_START = "on_tool_start"
    TOOL_END = "on_tool_end"
    ANALYST_META = "on_analyst_meta"
    CUSTOM_EVENT = "on_custom_event"
    ERROR = "on_error"
    END = "end"


STREAM_EVENT_TYPES: set[EventType] = {
    EventType.CHAT_MODEL_STREAM,
    EventType.TOOL_START,
    EventType.TOOL_END,
    EventType.ANALYST_META,
    EventType.CUSTOM_EVENT,
    EventType.ERROR,
    EventType.END,
}


class EventEnvelope(BaseModel):
    event_type: EventType
    data: Optional[Any] = None
    session_id: Optional[str] = None
    user_id: Optional[str] = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    event_id: Optional[str] = None

    model_config = ConfigDict(extra="allow")

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "event_type": self.event_type.value,
            "created_at": self.created_at,
        }

        if self.data is not None:
            payload["data"] = self.data
        if self.session_id:
            payload["session_id"] = str(self.session_id)
        if self.user_id:
            payload["user_id"] = str(self.user_id)
        if self.event_id:
            payload["event_id"] = self.event_id

        return payload
