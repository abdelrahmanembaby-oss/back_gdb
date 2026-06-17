"""This file contains the chat schema for the application."""

import re
from typing import List, Literal, Optional
from enum import Enum
from uuid import UUID
from pydantic import (
    BaseModel,
    Field,
    field_validator,
)
from langchain_core.messages import AnyMessage
from app.schemas.files import FileInfo
from app.core.execution.contracts import TaskExecutionResult
from pydantic_core import PydanticCustomError


class Message(BaseModel):
    """Message model for chat endpoint.

    Attributes:
        role: The role of the message sender (user or assistant).
        content: The content of the message.
    """

    model_config = {"extra": "ignore"}

    role: Literal["user", "assistant", "system"] = Field(..., description="The role of the message sender")
    content: str = Field(..., description="The content of the message", min_length=1, max_length=10000)

    @field_validator("content")
    @classmethod
    def validate_content(cls, v: str) -> str:
        """Validate the message content.

        Args:
            v: The content to validate

        Returns:
            str: The validated content

        Raises:
            PydanticCustomError: If the content contains disallowed patterns
        """
        # Check for potentially harmful script tags
        if re.search(r"<script.*?>.*?</script>", v, re.IGNORECASE | re.DOTALL):
            raise PydanticCustomError("content_script_tag", "Content contains potentially harmful script tags")

        # Check for null bytes
        if "\0" in v:
            raise PydanticCustomError("content_null_byte", "Content contains null bytes")

        return v


class LLMProvider(str, Enum):
    """Supported LLM providers."""

    OPENAI = "openai"
    GOOGLE = "google_genai"


class ChatRequest(BaseModel):
    """Request model for sending a chat query to the agent.

    Attributes:
        query (str): The user's input text for the chat session.
        provider (Optional[LLMProvider]): Preferred LLM provider.
    """

    model_config = {"extra": "forbid"}

    query: str
    provider: Optional[LLMProvider] = Field(default=None, description="Preferred LLM provider")


class TaskUpdateRequest(BaseModel):
    """Request model for updating the agent state with task update.

    Attributes:
        task_id (Optional[int]): Internal task ID.
        session_id (Optional[UUID]): The session ID of the chat.
        result (TaskExecutionResult): The formal result from the execution engine.
    """

    model_config = {"extra": "forbid"}

    task_id: Optional[UUID] = None
    session_id: Optional[UUID] = None
    result: TaskExecutionResult


class AgentContext(BaseModel):
    """Context object passed to the agent.

    Attributes:
        files: List of file info objects for this session.
        session_id: The ID of the current session.
        user_id: The ID of the user making the request (optional).
        is_manual_invocation: True if the agent was triggered without user input.
        selected_provider: Optional preferred provider selected by the user.
    """

    files: List[FileInfo] = Field(default_factory=list, description="List of file names in this session")
    session_id: UUID = Field(..., description="ID of the session")
    user_id: Optional[UUID] = Field(None, description="ID of the user")
    is_manual_invocation: Optional[bool] = Field(
        default=False, description="True if the agent was triggered without user input"
    )
    selected_provider: Optional[LLMProvider] = Field(
        default=None, description="Optional preferred provider selected by the user"
    )

    @property
    def files_str(self) -> str:
        """Return files as compact per-asset blocks for the LLM."""
        if not self.files:
            return "No assets available"

        lines: list[str] = ["Available assets:"]
        children_by_container: dict[str, list[FileInfo]] = {}
        for item in self.files:
            if item.container_asset_id:
                children_by_container.setdefault(str(item.container_asset_id), []).append(item)

        for f in self.files:
            if f.container_asset_id and f.asset_role == "container_child":
                continue
            if f.kind == "thematic_map":
                meta = f.metadata or {}
                col = meta.get("column")
                base = meta.get("base_asset_name", "Unknown")
                color_scheme = meta.get("color_scheme") or "unknown"
                detail = f"{f.file_format} (Col: {col}, Base: {base}, Colors: {color_scheme})"
                lines.extend(
                    [
                        f"- name: {f.name}",
                        f"  asset_alias: {f.asset_alias or 'N/A'}",
                        "  kind: thematic_map",
                        f"  details: {detail}",
                        "",
                    ]
                )
            else:
                format_name = f.file_format or "N/A"
                if f.kind == "tabular" and format_name == "parquet":
                    format_name = "parquet (tabular)"
                elif f.kind == "vector" and format_name == "geoparquet":
                    format_name = "geoparquet (vector)"
                elif f.kind == "vector" and format_name == "parquet":
                    format_name = "parquet (vector)"
                elif f.kind == "tabular" and format_name == "csv":
                    format_name = "csv (tabular)"

                entry = [
                    f"- name: {f.name}",
                    f"  asset_alias: {f.asset_alias or 'N/A'}",
                    f"  kind: {f.kind}",
                    f"  format: {format_name}",
                    f"  size: {f.size or 'N/A'}",
                ]
                meta = f.metadata or {}
                if f.asset_role:
                    entry.append(f"  asset_role: {f.asset_role}")
                if meta.get("container_type") or f.asset_role == "container":
                    entry.append(f"  container_type: {meta.get('container_type') or f.file_format or 'container'}")
                    child_lines = []
                    for child in children_by_container.get(str(f.asset_id), [])[:30]:
                        child_meta = child.metadata or {}
                        capability = child_meta.get("processing_capability") or "unknown"
                        item_type = child_meta.get("gdb_item_type") or child.kind
                        editable = (
                            child.kind == "vector"
                            and capability == "map"
                            and child_meta.get("gdb_item_type") not in {"system_table", "metadata_table", "multipatch"}
                        )
                        fields = [
                            str(field.get("name"))
                            for field in (child_meta.get("fields") or child_meta.get("schema") or [])
                            if isinstance(field, dict) and field.get("name")
                        ][:12]
                        child_lines.append(
                            "    - "
                            f"name: {child.name}; asset_alias: {child.asset_alias or 'N/A'}; "
                            f"kind: {child.kind}; type: {item_type}; "
                            f"capability: {capability}; editable: {'yes' if editable else 'no'}; "
                            f"group: {child_meta.get('source_group_path') or '-'}; "
                            f"geometry_family: {child_meta.get('geometry_family') or '-'}; "
                            f"fields: {', '.join(fields) if fields else '-'}"
                        )
                    if child_lines:
                        entry.append("  children:")
                        entry.extend(child_lines)
                    entry.append("  rule: parent container is inspect-only; query/edit child assets only")
                elif f.asset_role == "container_child" or f.container_asset_id:
                    entry.append(f"  container_asset_id: {f.container_asset_id}")
                    entry.append(f"  source_layer_name: {meta.get('source_layer_name') or '-'}")
                    entry.append(f"  source_group_path: {meta.get('source_group_path') or '-'}")
                    entry.append(f"  processing_capability: {meta.get('processing_capability') or '-'}")
                    entry.append(f"  geometry_family: {meta.get('geometry_family') or '-'}")
                if f.created_at:
                    entry.append(f"  created_at: {f.created_at}")
                entry.append("")
                lines.extend(entry)
        return "\n".join(lines).rstrip()


class ChatResponse(BaseModel):
    """Response model for chat endpoint.

    Attributes:
        messages: List of messages in the conversation.
    """

    messages: List[AnyMessage] = Field(..., description="List of messages in the conversation")


class TaskUpdateResponse(BaseModel):
    """Response model for task update webhook.

    Attributes:
        status (str): Status of the update processing (e.g. "ok", "error").
        detail (Optional[str]): Optional detail message for debugging or retry logic.
    """

    status: Literal["ok", "error"]
    detail: Optional[str] = None


class StreamResponse(BaseModel):
    """Response model for stream endpoint.

    Attributes:
        status: Status message indicating the stream request was processed.
    """

    status: Literal["ok"] = Field(default="ok", description="Status message")


class AbortStreamResponse(BaseModel):
    """Response model for stream abort endpoint.

    Attributes:
        status: Status message indicating the abort signal was sent.
        message: Human-readable message describing the action.
    """

    status: Literal["ok"] = Field(default="ok", description="Status message")
    message: str = Field(..., description="Human-readable message describing the action")


class ClearChatHistoryResponse(BaseModel):
    """Response model for clearing chat history.

    Attributes:
        message: Success message indicating the chat history was cleared.
    """

    message: str = Field(..., description="Success message")
