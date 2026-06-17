"""LangGraph Agent rewritten using LangChain v1 `create_agent`.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any, AsyncGenerator, Callable, Literal, Optional, Union

import psycopg
from langchain.agents import AgentState, create_agent
from langchain.agents.middleware import (
    AgentMiddleware,
    ExtendedModelResponse,
    ModelCallLimitMiddleware,
    ModelRequest,
    ModelResponse,
    ModelRetryMiddleware,
    PIIMiddleware,
    hook_config,
)
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import BaseTool
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command
from typing_extensions import NotRequired

from app.core.config import Environment, settings
from app.core.logging import logger
from app.core.llm_factory import get_llm
from app.core.prompts.analyst import analyst_system_prompt
from app.core.tool_registry import load_all_tools_from_db
from app.services.config_service import config_service
from app.events.types import EventEnvelope, EventType
from app.schemas.agent import AgentContext
from app.services.pg_pool import get_async_pg_pool
from app.utils.serialization import TASK_PAYLOAD_MAX_CHARS
from app.utils.message import introduction_msg, is_small_talk, user_friendly_error_msg
from app.utils.graph import _try_parse_content_list


# ---------------------------------------------------------------------------
# Custom state
# ---------------------------------------------------------------------------

class AppState(AgentState):
    """Extends AgentState with app-specific fields."""
    session_id: NotRequired[str]
    user_id: NotRequired[str | None]
    files: NotRequired[str | None]
    selected_provider: NotRequired[str | None]
    selected_model: NotRequired[str | None]
    resolved_llm_model: NotRequired[str | None]
    routing_category: NotRequired[str | None]
    routing_reasoning: NotRequired[str | None]
    routing_memory: NotRequired[dict[str, Any] | None]
    task_scheduled: NotRequired[bool]
    is_manual_invocation: NotRequired[bool]


def _normalize_message_content(content: Any) -> Any:
    if not isinstance(content, list):
        return content

    normalized: list[Any] = []
    for block in content:
        if isinstance(block, str):
            if block.strip():
                normalized.append({"type": "text", "text": block})
            continue
        normalized.append(block)
    return normalized


def _normalize_message_objects(messages: list[Any]) -> list[Any]:
    normalized_messages: list[Any] = []
    changed = False

    for msg in messages:
        if not isinstance(msg, (AIMessage, HumanMessage, SystemMessage, ToolMessage)):
            normalized_messages.append(msg)
            continue

        content = getattr(msg, "content", None)
        normalized_content = _normalize_message_content(content)
        if normalized_content is content:
            normalized_messages.append(msg)
            continue

        changed = True
        normalized_messages.append(msg.model_copy(update={"content": normalized_content}))

    return normalized_messages if changed else messages


def _drop_leading_non_human(messages: list[Any]) -> list[Any]:
    for idx, msg in enumerate(messages):
        if isinstance(msg, HumanMessage):
            return messages[idx:]
    return []


def _trim_messages_for_model(messages: list[Any], max_messages: int) -> list[Any]:
    if not messages:
        return []

    if max_messages <= 0:
        return []

    if len(messages) <= max_messages:
        return messages

    included_indexes: set[int] = set()
    tool_indexes_by_call_id: dict[str, list[int]] = {}
    conversational_count = 0

    for idx in range(len(messages) - 1, -1, -1):
        msg = messages[idx]

        if isinstance(msg, ToolMessage):
            tool_call_id = getattr(msg, "tool_call_id", None)
            if tool_call_id:
                tool_indexes_by_call_id.setdefault(tool_call_id, []).append(idx)
            continue

        if conversational_count >= max_messages:
            continue

        included_indexes.add(idx)
        conversational_count += 1

        if isinstance(msg, AIMessage) and msg.tool_calls:
            for call in msg.tool_calls:
                call_id = call.get("id")
                if not call_id:
                    continue
                included_indexes.update(tool_indexes_by_call_id.get(call_id, []))

    trimmed = [messages[idx] for idx in sorted(included_indexes)]
    return _drop_leading_non_human(trimmed)


def _sanitize_messages_for_model(messages: list[Any]) -> list[Any]:
    normalized = list(_normalize_message_objects(messages))
    if not normalized:
        return normalized

    sanitized: list[Any] = []
    ts = datetime.now(timezone.utc).isoformat()
    i = 0

    while i < len(normalized):
        msg = normalized[i]

        if isinstance(msg, ToolMessage):
            i += 1
            continue

        sanitized.append(msg)

        if isinstance(msg, AIMessage) and msg.tool_calls:
            seen_ids: set[str] = set()
            j = i + 1
            while j < len(normalized) and isinstance(normalized[j], ToolMessage):
                tool_msg = normalized[j]
                sanitized.append(tool_msg)
                if getattr(tool_msg, "tool_call_id", None):
                    seen_ids.add(tool_msg.tool_call_id)
                j += 1

            missing = [
                tc["id"]
                for tc in msg.tool_calls
                if tc.get("id") and tc["id"] not in seen_ids
            ]
            for tool_call_id in missing:
                sanitized.append(
                    ToolMessage(
                        content="EMPTY: tool call not completed",
                        tool_call_id=tool_call_id,
                        name=next(
                            (
                                tc["name"]
                                for tc in msg.tool_calls
                                if tc.get("id") == tool_call_id
                            ),
                            "unknown_tool",
                        ),
                        additional_kwargs={"created_at": ts, "isFiller": True},
                    )
                )

            i = j
            continue

        i += 1

    return _drop_leading_non_human(sanitized)


def _repair_orphaned_tool_calls(messages: list[Any]) -> tuple[list[Any], bool]:
    if not messages:
        return messages, False

    repaired: list[Any] = []
    changed = False
    ts = datetime.now(timezone.utc).isoformat()
    i = 0

    while i < len(messages):
        msg = messages[i]
        repaired.append(msg)

        if isinstance(msg, AIMessage) and msg.tool_calls:
            seen_ids: set[str] = set()
            j = i + 1
            while j < len(messages) and isinstance(messages[j], ToolMessage):
                tool_msg = messages[j]
                repaired.append(tool_msg)
                if getattr(tool_msg, "tool_call_id", None):
                    seen_ids.add(tool_msg.tool_call_id)
                j += 1

            missing = [
                tc["id"]
                for tc in msg.tool_calls
                if tc.get("id") and tc["id"] not in seen_ids
            ]
            if missing:
                changed = True
                for tool_call_id in missing:
                    repaired.append(
                        ToolMessage(
                            content="EMPTY: tool call not completed",
                            tool_call_id=tool_call_id,
                            name=next(
                                (
                                    tc["name"]
                                    for tc in msg.tool_calls
                                    if tc.get("id") == tool_call_id
                                ),
                                "unknown_tool",
                            ),
                            additional_kwargs={"created_at": ts, "isFiller": True},
                        )
                    )

            i = j
            continue

        i += 1

    return repaired, changed


_DB_CONNECTION_ERROR_FRAGMENTS = (
    "ssl error: bad length",
    "ssl syscall error",
    "eof detected",
    "no connection to the server",
    "connection is lost",
    "consuming input failed",
    "sending query and params failed",
    "sending prepared query failed",
)


def _iter_exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc

    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__

    return chain


def is_db_connection_error(exc: BaseException) -> bool:
    """Detect transient Postgres/checkpointer connection failures."""
    for err in _iter_exception_chain(exc):
        if isinstance(err, (psycopg.OperationalError, psycopg.InterfaceError)):
            return True

        msg = str(err).lower()
        if any(fragment in msg for fragment in _DB_CONNECTION_ERROR_FRAGMENTS):
            return True

    return False


class ResilientPostgresSaver(AsyncPostgresSaver):
    """AsyncPostgresSaver with per-operation retry for transient connection drops.

    The pool's check_connection validates before handing out a connection but cannot
    prevent failures mid-write. This wrapper retries aput/aput_writes/aget_tuple so
    a single bad connection doesn't fail the whole stream.
    """

    _MAX_RETRIES = 2

    async def _retry(self, coro_func, *args, **kwargs):
        for attempt in range(self._MAX_RETRIES + 1):
            try:
                return await coro_func(*args, **kwargs)
            except Exception as exc:
                if attempt < self._MAX_RETRIES and is_db_connection_error(exc):
                    logger.warning(
                        "checkpointer_op_retry",
                        op=coro_func.__name__,
                        attempt=attempt + 1,
                        error=str(exc),
                    )
                    continue
                raise

    async def aget_tuple(self, config):
        return await self._retry(super().aget_tuple, config)

    async def aput(self, config, checkpoint, metadata, new_versions):
        return await self._retry(super().aput, config, checkpoint, metadata, new_versions)

    async def aput_writes(self, config, writes, task_id, task_path: str = ""):
        return await self._retry(super().aput_writes, config, writes, task_id, task_path)


# ---------------------------------------------------------------------------
# Middleware 1 – Transient message trimming
#   Limits model-visible context without deleting persisted graph history.
# ---------------------------------------------------------------------------


class TransientMessageWindowMiddleware(AgentMiddleware[AppState]):
    """Expose only the last N messages to downstream model middleware."""

    state_schema = AppState

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        full_messages = list(request.messages)
        max_messages = config_service.get("ai.max_context_messages", 30)
        trimmed_messages = _trim_messages_for_model(full_messages, max_messages)
        temp_state = {**request.state, "messages": trimmed_messages}
        return await handler(request.override(messages=trimmed_messages, state=temp_state))


# ---------------------------------------------------------------------------
# Middleware 2 – Message preprocessing
#   Normalizes content and repairs orphaned tool calls transiently.
# ---------------------------------------------------------------------------


class PreprocessMessagesMiddleware(AgentMiddleware[AppState]):
    """Repair orphaned tool calls and sanitize messages before each model call.

    before_model: permanently removes orphaned AIMessages from the checkpoint
                  using RemoveMessage so the corruption is fixed once and saved.
    awrap_model_call: sanitizes the model-visible message list transiently
                      (handles edge cases where before_model hasn't run yet).
    """

    state_schema = AppState

    def before_model(
        self, state: AppState, runtime: Runtime
    ) -> dict[str, Any] | None:
        from langchain_core.messages import RemoveMessage

        messages = list(state.get("messages", []))
        # Find AIMessages whose tool_call_ids have no matching ToolMessage response
        tool_msg_ids: set[str] = {
            getattr(m, "tool_call_id", None)
            for m in messages
            if isinstance(m, ToolMessage)
        } - {None}

        to_remove: list[RemoveMessage] = []
        ts = datetime.now(timezone.utc).isoformat()
        fillers: list[ToolMessage] = []

        for msg in messages:
            if not (isinstance(msg, AIMessage) and msg.tool_calls):
                continue
            for tc in msg.tool_calls:
                tc_id = tc.get("id")
                if tc_id and tc_id not in tool_msg_ids:
                    # This AIMessage has an unresponded tool call —
                    # remove the whole AIMessage and add a filler ToolMessage.
                    # (Removing just the AIMessage is safest; the model will
                    # see the gap as if the call never happened.)
                    to_remove.append(RemoveMessage(id=msg.id))
                    fillers.append(ToolMessage(
                        content="EMPTY: tool call not completed",
                        tool_call_id=tc_id,
                        name=tc.get("name", "unknown_tool"),
                        additional_kwargs={"created_at": ts, "isFiller": True},
                    ))
                    break  # one removal per AIMessage is enough

        if not to_remove:
            return None

        logger.warning(
            "preprocess_middleware_removing_orphaned_tool_calls",
            count=len(to_remove),
        )
        # Return removals + fillers; add_messages reducer handles both correctly:
        # RemoveMessage deletes by ID, ToolMessage appends.
        # The sanitize step in awrap_model_call will order them correctly for
        # the current call.
        return {"messages": to_remove + fillers}

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        # request.messages is what the LLM actually receives (not request.state["messages"])
        messages = list(request.messages)
        sanitized_messages = _sanitize_messages_for_model(messages)
        temp_state = {**request.state, "messages": sanitized_messages}
        return await handler(request.override(messages=sanitized_messages, state=temp_state))


# ---------------------------------------------------------------------------
# Middleware 2 – Small-talk short-circuit
#   Detects small-talk / identity questions on the first human message of a
#   turn and returns a canned response without calling the LLM.
# ---------------------------------------------------------------------------


class SmallTalkMiddleware(AgentMiddleware[AppState]):
    """Skip the LLM entirely for small-talk / greeting messages."""

    state_schema = AppState

    @hook_config(can_jump_to=["end"])
    def before_model(
        self, state: AppState, runtime: Runtime
    ) -> dict[str, Any] | None:
        msgs = state.get("messages", [])
        last = msgs[-1] if msgs else None
        if not (last and isinstance(last, HumanMessage) and is_small_talk(last.content)):
            return None

        ts = datetime.now(timezone.utc).isoformat()
        return {
            "messages": [
                AIMessage(
                    content=introduction_msg,
                    additional_kwargs={
                        "created_at": ts,
                        "is_custom_response": True,
                        "is_identity": True,
                    },
                )
            ],
            "jump_to": "end",
        }


# ---------------------------------------------------------------------------
# Middleware 3 – Query Routing
#   Analyzes the conversation history to decide the best GIS model for the turn.
# ---------------------------------------------------------------------------


class QueryRouterMiddleware(AgentMiddleware[AppState]):
    """Decide the best GIS model for the current turn based on intent and history."""

    state_schema = AppState

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> Union[ModelResponse, ExtendedModelResponse]:
        from app.core.agents.router import route_conversation
        from app.core.agents.router import _get_model_map
        from app.schemas.agent import LLMProvider

        state = request.state
        messages = state.get("messages", [])
        selected_provider_raw = state.get("selected_provider")
        selected_provider: LLMProvider | None = None
        if isinstance(selected_provider_raw, LLMProvider):
            selected_provider = selected_provider_raw
        elif selected_provider_raw:
            try:
                selected_provider = LLMProvider(str(selected_provider_raw))
            except Exception:
                selected_provider = None

        # 1. Handle Task Update Resumes
        latest_user_msg = next((m for m in reversed(messages) if isinstance(m, HumanMessage)), None)
        latest_user_kwargs = getattr(latest_user_msg, "additional_kwargs", None) or {}
        if latest_user_kwargs.get("is_task_update"):
            if not state.get("selected_model"):
                # Try to reuse the model from the last assistant message in this thread.
                last_ai = next((m for m in reversed(messages) if isinstance(m, AIMessage)), None)
                last_kwargs = getattr(last_ai, "additional_kwargs", None) or {}
                last_model = last_kwargs.get("selected_model")
                last_category = last_kwargs.get("routing_category")
                
                if last_model:
                    model_to_use = last_model
                    category_to_use = last_category
                    reasoning_to_use = "Task update resume; reusing model from thread history."
                else:
                    model_map = _get_model_map(selected_provider)
                    model_to_use = model_map.get("EXECUTION", "openai:gpt-4.1")
                    category_to_use = "EXECUTION"
                    reasoning_to_use = "Task update resume fallback; defaulting to heavy execution."
                
                # Apply transiently and return persistent Command
                state["selected_model"] = model_to_use
                state["routing_category"] = category_to_use
                state["routing_reasoning"] = reasoning_to_use
                response = await handler(request.override(state=state))
                return ExtendedModelResponse(
                    model_response=response,
                    command=Command(update={
                        "selected_model": model_to_use,
                        "routing_category": category_to_use,
                        "routing_reasoning": reasoning_to_use,
                    })
                )
            return await handler(request)

        # 2. Skip routing for mid-turn iterations — only route on a fresh HumanMessage.
        last_msg = messages[-1] if messages else None
        if not isinstance(last_msg, HumanMessage) and state.get("selected_model"):
            return await handler(request)

        # 3. Perform Routing
        try:
            previous_memory = state.get("routing_memory")
            decision = await route_conversation(
                messages,
                previous_memory=previous_memory,
                provider=selected_provider,
                user_id=state.get("user_id"),
                session_id=state.get("session_id"),
            )

            # Apply transiently for subsequent middlewares (e.g. DynamicModelMiddleware)
            state["selected_model"] = decision.selected_model
            state["routing_category"] = decision.category
            state["routing_reasoning"] = decision.reasoning

            # Execute model
            response = await handler(request.override(state=state))

            # Return ExtendedModelResponse to PERSIST routing to graph checkpoint
            update = {
                "selected_model": decision.selected_model,
                "routing_category": decision.category,
                "routing_reasoning": decision.reasoning,
                "routing_memory": decision.memory.model_dump(),
                "selected_provider": (
                    decision.provider.value
                    if decision.provider
                    else (selected_provider.value if selected_provider else None)
                ),
            }

            return ExtendedModelResponse(
                model_response=response,
                command=Command(update=update)
            )

        except Exception as e:
            logger.error("agent_router_failed", error=str(e))
            if not state.get("selected_model"):
                model_map = _get_model_map(selected_provider)
                fallback_model = model_map.get("EXECUTION", "openai:gpt-4.1")
                state["selected_model"] = fallback_model
                return ExtendedModelResponse(
                    model_response=await handler(request.override(state=state)),
                    command=Command(update={"selected_model": fallback_model})
                )
            return await handler(request.override(state=state))


# ---------------------------------------------------------------------------
# Middleware 4 – Dynamic system prompt
#   Injects the current session's file context into the analyst system prompt.
# ---------------------------------------------------------------------------


class DynamicSystemPromptMiddleware(AgentMiddleware[AppState]):
    """Rebuild the system prompt on every model call with live state.files."""

    state_schema = AppState

    @staticmethod
    def _render_analyst_prompt(files: str) -> str:
        return analyst_system_prompt.replace("{files}", files)

    @staticmethod
    def _normalize_system_blocks(blocks: list[Any]) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        for block in blocks:
            if isinstance(block, str):
                if block.strip():
                    normalized.append({"type": "text", "text": block})
                continue
            if isinstance(block, dict):
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    normalized.append(block)
                    continue
                normalized.append(block)
        return normalized

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        files = request.state.get("files") or "None"
        prompt_text = self._render_analyst_prompt(files)

        # Build from existing content blocks so we don't clobber other middleware
        existing_blocks = (
            self._normalize_system_blocks(list(request.system_message.content_blocks))
            if request.system_message
            else []
        )
        # Replace the first text block (the base prompt) or prepend it
        new_block = {"type": "text", "text": prompt_text}
        if existing_blocks and existing_blocks[0].get("type") == "text":
            new_content = [new_block] + existing_blocks[1:]
        else:
            new_content = [new_block] + existing_blocks

        new_system = SystemMessage(content=new_content)
        return await handler(request.override(system_message=new_system))


# ---------------------------------------------------------------------------
# Middleware 5 – Dynamic model selection
#   Picks the LLM from state.llm_model if set and preserves the default
#   graph behaviour for OpenAI tool parallelism.
# ---------------------------------------------------------------------------

import asyncio
from datetime import datetime, timezone

from app.services.llm_usage_service import write_usage_log


class DynamicModelMiddleware(AgentMiddleware[AppState]):
    """Select model + log LLM usage"""
    
    state_schema = AppState
    _model_cache: dict[str, Any] = {}



    async def awrap_model_call(self, request, handler):

        selected_model: str | None = request.state.get("selected_model")
        
        if not selected_model:
            return await handler(request)

        # ----------------------------------------
        # Resolve model (cached)
        # ----------------------------------------
        if selected_model not in self._model_cache:
            try:
                llm = await get_llm(
                    model_str=selected_model,
                    prompt_name="analyst_system",
                    parallel_tool_calls=False,
                )
                self._model_cache[selected_model] = llm
            except Exception as e:
                logger.error("dynamic_model_resolution_failed", model=selected_model, error=str(e))
                return await handler(request)

        resolved_llm = self._model_cache[selected_model]

        state = request.state
        state["resolved_llm_model"] = selected_model

        response = await handler(request.override(model=resolved_llm, state=state))
       
        try:
            input_tokens = 0
            output_tokens = 0
            cached_tokens = 0

            for msg in response.result:
               if isinstance(msg, AIMessage):
                    usage = getattr(msg, "usage_metadata", {}) or {}

                    input_tokens += usage.get("input_tokens", 0)
                    output_tokens += usage.get("output_tokens", 0)

                    cached_tokens += (
                       usage.get("input_token_details", {})
                       .get("cache_read", 0)
                  )

            await write_usage_log(
               user_id=state.get("user_id"),
               session_id=state.get("session_id"),
               model=selected_model,
               routing_category=state.get("routing_category"),
               call_type="agent",
               input_tokens=input_tokens,
               output_tokens=output_tokens,
               cached_tokens=cached_tokens,
               messages=request.messages,
            )

        except Exception as e:
                 logger.warning("token_logging_failed", error=str(e))

        stamped_result = []

        for message in response.result:
            if not isinstance(message, AIMessage):
                stamped_result.append(message)
                continue

            stamped_kwargs = {
                **(getattr(message, "additional_kwargs", {}) or {}),
            }

            if "created_at" not in stamped_kwargs:
                stamped_kwargs["created_at"] = datetime.now(timezone.utc).isoformat()

            if stamped_kwargs.get("is_custom_response"):
                stamped_kwargs.pop("selected_model", None)
                stamped_kwargs.pop("routing_category", None)
            else:
                stamped_kwargs["selected_model"] = selected_model
                stamped_kwargs["routing_category"] = state.get("routing_category")
                stamped_kwargs["routing_reasoning"] = state.get("routing_reasoning")

            stamped_result.append(
                message.model_copy(update={"additional_kwargs": stamped_kwargs})
            )

        return ModelResponse(
            result=stamped_result,
            structured_response=response.structured_response,
        )

# ---------------------------------------------------------------------------
# Middleware 5b – Harmful short-circuit
#   Returns a hardcoded response for HARMFUL-classified requests, skipping
#   the LLM entirely. No model call = no jailbreak surface.
# ---------------------------------------------------------------------------

HARMFUL_CANNED_RESPONSE = (
    "I'm not able to assist with that request. "
    "Is there a GIS task I can help you with?"
)


class HarmfulShortCircuitMiddleware(AgentMiddleware[AppState]):
    """Skip the LLM entirely when routing_category is HARMFUL."""

    state_schema = AppState

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        if request.state.get("routing_category") != "HARMFUL":
            return await handler(request)

        ts = datetime.now(timezone.utc).isoformat()
        return ModelResponse(
            result=[
                AIMessage(
                    content=HARMFUL_CANNED_RESPONSE,
                    additional_kwargs={
                        "created_at": ts,
                        "is_custom_response": True,
                        "routing_category": "HARMFUL",
                    },
                )
            ],
            structured_response=None,
        )


# ---------------------------------------------------------------------------
# Middleware 6 – Single-tool-call guard
#   Forces at most one tool call per model turn.
# ---------------------------------------------------------------------------


class SingleToolCallGuardMiddleware(AgentMiddleware[AppState]):
    """Block parallel tool calls by keeping only the first call each turn.

    Intercepts the raw model response in awrap_model_call (before it is
    committed to state or any tool is scheduled), so the AI message that
    gets persisted already has at most one tool_call.  This works for all
    providers including Gemini, which ignores the parallel_tool_calls API
    parameter entirely.
    """

    state_schema = AppState

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        response: ModelResponse = await handler(request)

        patched: list[Any] = []
        for message in response.result:
            if not isinstance(message, AIMessage) or len(message.tool_calls) <= 1:
                patched.append(message)
                continue

            allowed_call = message.tool_calls[0]
            blocked_calls = message.tool_calls[1:]
            logger.warning(
                "single_tool_call_guard_blocked_parallel_calls",
                allowed_tool=allowed_call.get("name"),
                blocked_count=len(blocked_calls),
            )
            patched.append(message.model_copy(update={"tool_calls": [allowed_call]}))

        return ModelResponse(result=patched, structured_response=response.structured_response)


# ---------------------------------------------------------------------------
# Middleware 7 – LLM retry
#   Retries the model call up to max_llm_call_retries times on transient errors.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Middleware 8 – Background job short-circuit
#   After a background tool runs and sets task_scheduled=True in state,
#   this fires before the next model call and exits the agent loop.
# ---------------------------------------------------------------------------


class BackgroundJobMiddleware(AgentMiddleware[AppState]):
    """Jump to end before the next LLM call if a background job was scheduled."""

    state_schema = AppState

    @hook_config(can_jump_to=["end"])
    def before_model(self, state: AppState, runtime: Runtime) -> dict | None:
        if state.get("task_scheduled"):
            return {"jump_to": "end"}
        return None


# ---------------------------------------------------------------------------
# Middleware 9 – Tool execution
#   Runs every tool inside task_scope and enriches args with session context.
#   Sets task_scheduled=True in state for background tools via Command.
# ---------------------------------------------------------------------------


class ToolExecutionMiddleware(AgentMiddleware[AppState]):

    state_schema = AppState

    def __init__(self, agent: "LangGraphAgent"):
        super().__init__()
        self._agent = agent

    async def awrap_tool_call(self, request, handler: Callable):
        from app.sdk.runtime import task_scope
        from app.utils.files import get_current_workspace

        state: AppState = request.state
        session_id: str = state.get("session_id", "")
        user_id_raw = state.get("user_id")
        user_id_str: str | None = str(user_id_raw) if user_id_raw is not None else None
        tool_call = request.tool_call
        tool_name: str = tool_call["name"]
        ts = datetime.now(timezone.utc).isoformat()

        enriched_args = {
            **tool_call.get("args", {}),
            "session_id": session_id,
            "toolcall_id": tool_call["id"],
            "user_id": user_id_str,
            "llm_model": state.get("resolved_llm_model") or state.get("selected_model"),
        }

        with task_scope(
            session_id=session_id,
            user_id=user_id_str,
            workspace_path=str(get_current_workspace(session_id)),
        ):
            try:
                if self._agent._is_background_job_tool(tool_name):
                    from app.core.execution.dispatcher import TaskDispatcher
                    from app.core.tool_registry import resolve_tool_spec, serialize_tool_output
                    from app.utils.serialization import sanitize_json_payload

                    spec = await resolve_tool_spec(tool_name)
                    clean_args = sanitize_json_payload(tool_call.get("args", {}))
                    await TaskDispatcher.dispatch(
                        session_id=session_id,
                        name=tool_name,
                        args=clean_args,
                        user_id=user_id_str,
                        toolcall_id=tool_call["id"],
                        description=spec.display_name,
                        tool_display_name=spec.display_name,
                        is_background=True,
                        llm_model=state.get("resolved_llm_model") or state.get("selected_model"),
                    )
                    tool_result = serialize_tool_output(
                        {
                            "message": "Executing...",
                            "status": "submitted",
                        }
                    )
                else:
                    result_msg = await handler(
                        request.override(
                            tool_call={**tool_call, "args": enriched_args}
                        )
                    )
                    tool_result = result_msg.content
            except Exception as e:
                if self._agent.tools_by_name.get(tool_name) is None:
                    tool_result = f"Tool '{tool_name}' not found."
                else:
                    logger.error(f"Tool '{tool_name}' failed: {e}", exc_info=True)
                    tool_result = f"Tool '{tool_name}' failed at platform level. Check server logs for details."

        # Global size guard: Truncate tool output if it exceeds character limit.
        # get_dataset_metadata is exempt because silent schema truncation causes
        # false "column does not exist" reasoning on wide vector datasets.
        MAX_TOOL_RESULT_CHARS = TASK_PAYLOAD_MAX_CHARS
        if (
            tool_name != "get_dataset_metadata"
            and isinstance(tool_result, str)
            and len(tool_result) > MAX_TOOL_RESULT_CHARS
        ):
            orig_len = len(tool_result)
            tool_result = (
                tool_result[:MAX_TOOL_RESULT_CHARS]
                + f"\n\n[TRUNCATED: Result exceeded {MAX_TOOL_RESULT_CHARS} characters. "
                f"Original size: {orig_len} characters. Use more specific filters or "
                "queries if you need the full data.]"
            )

        output_msg = ToolMessage(
            content=tool_result,
            name=tool_name,
            tool_call_id=tool_call["id"],
            additional_kwargs={"created_at": ts},
        )

        if self._agent._is_background_job_tool(tool_name):
            has_error = True  # pessimistic default
            try:
                parsed = json.loads(tool_result) if isinstance(tool_result, str) else {}
                has_error = parsed.get("status") == "error"
            except (json.JSONDecodeError, AttributeError):
                pass  # malformed response → treat as error, don't schedule
            if has_error:
                logger.warning(
                    f"Agent Graph: Background tool '{tool_name}' returned an error."
                )
            return Command(
                update={"messages": [output_msg], "task_scheduled": not has_error},
            )

        return output_msg



# ---------------------------------------------------------------------------
# Main agent class
# ---------------------------------------------------------------------------

class LangGraphAgent:
    """LangChain v1 agent.
    """

    def __init__(self):
        self.tools: list[BaseTool] = []
        self.tools_by_name: dict[str, BaseTool] = {}
        self._graph: Optional[CompiledStateGraph] = None
        self._checkpointer: Optional[Any] = None
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _ensure_graph(self) -> None:
        """Lazily compile the graph (tools loaded once per process)."""
        # Self-healing: Verify checkpointer pool is still alive and valid.
        if self._graph is not None and self._checkpointer is not None:
            try:
                current_pool = await get_async_pg_pool()
                # AsyncPostgresSaver stores the pool in the .conn attribute.
                if current_pool is None or self._checkpointer.conn.closed or self._checkpointer.conn is not current_pool:
                    logger.info("Agent Graph: Connection pool is stale or closed. Invalidating graph.")
                    async with self._lock:
                        self._graph = None
                        self._checkpointer = None
            except Exception as e:
                logger.warning(f"Agent Graph: Pool health check failed: {e}")
                async with self._lock:
                    self._graph = None
                    self._checkpointer = None

        if self._graph is None:
            async with self._lock:
                if self._graph is None:
                    self._graph = await self._create_graph()

    def _build_run_config(self, context: AgentContext) -> dict:
        """Build the LangGraph run config from an AgentContext."""
        from app.core.context import get_trace_id
        from app.utils.langfuse_usage import get_langfuse_handler

        user_id_str = str(context.user_id) if context.user_id is not None else "unknown"
        trace_id = get_trace_id()

        handler = get_langfuse_handler()
        callbacks = [handler] if handler else []

        return {
            "configurable": {"thread_id": str(context.session_id)},
            "callbacks": callbacks,
            "metadata": {
                "user_id": user_id_str,
                "session_id": str(context.session_id),
                "trace_id": trace_id,
                "environment": settings.ENVIRONMENT.value,
                "debug": False,
                "langfuse_user_id": user_id_str,
                "langfuse_session_id": str(context.session_id),
                "langfuse_tags": [settings.ENVIRONMENT.value],
            },
        }

    # ------------------------------------------------------------------
    # Tool management
    # ------------------------------------------------------------------

    async def refresh_tools(self) -> None:
        """Reload tools from DB and invalidate graph."""
        try:
            logger.info("Agent Graph: Starting tool refresh")
            self.tools = await load_all_tools_from_db()
            self.tools_by_name = {tool.name: tool for tool in self.tools}
            logger.info(
                f"Agent Graph: Refresh complete. Tools available: {list(self.tools_by_name)}"
            )
            self._graph = None
            logger.info("tools_refreshed", count=len(self.tools))
        except Exception as e:
            logger.error("tool_refresh_failed", error=str(e), exc_info=True)

    def _is_background_job_tool(self, tool_name: str) -> bool:
        """Check if a tool is configured to run as a background task."""
        tool = self.tools_by_name.get(tool_name)
        if not tool or not hasattr(tool, "metadata"):
            return False
        return tool.metadata.get("is_background", False)

    # ------------------------------------------------------------------
    # Chunk / streaming helpers (unchanged from original)
    # ------------------------------------------------------------------

    def _normalize_chunk_content(self, content: Any) -> tuple[str, str]:
        """Returns (display_text, reasoning_text)."""
        text_parts: list[str] = []
        reasoning_parts: list[str] = []

        # Guard: gpt-5.x may produce stringified list content during streaming
        if isinstance(content, str) and content.startswith("["):
            parsed = _try_parse_content_list(content)
            if parsed is not None:
                content = parsed

        if isinstance(content, list):
            for part in content:
                if isinstance(part, str):
                    if part:  # Keep all non-empty strings, including whitespace
                        text_parts.append(part)
                    continue
                if isinstance(part, dict):
                    part_type = part.get("type", "")
                    # Drop Gemini thinking blocks (type="thinking") — internal
                    # reasoning that must not be streamed to the frontend.
                    if part_type == "thinking":
                        continue
                    # Drop Claude extended-thinking blocks (extras/signature).
                    if "extras" in part and "signature" in part.get("extras", {}):
                        continue
                    text = part.get("text")
                    if isinstance(text, str) and text: # Keep all non-empty strings
                        text_parts.append(text)
        elif isinstance(content, str):
            if content:
                text_parts.append(content)

        return "".join(text_parts), "".join(reasoning_parts)

    # ------------------------------------------------------------------
    # Graph lifecycle
    # ------------------------------------------------------------------

    async def _create_graph(self) -> Optional[CompiledStateGraph]:
        """Compile the LangChain v1 agent graph."""
        if self._graph is not None:
            return self._graph

        await self.refresh_tools()

        try:
            # Resolve the default LLM (tools will be bound by create_agent internally)
            base_llm = await get_llm(
                prompt_name="analyst_system", parallel_tool_calls=False
            )

            from app.services.config_service import config_service
            max_iterations = config_service.get(
                "quota.max_agent_iterations", settings.ai.max_iterations
            )

            # Build middleware stack (order matters – see execution-order docs)
            middleware = [
                TransientMessageWindowMiddleware(),  # 1. bound model-visible context
                PreprocessMessagesMiddleware(),      # 2. fix orphaned tool calls transiently
                SmallTalkMiddleware(),               # 3. short-circuit small talk
                QueryRouterMiddleware(),             # 4. decide model based on intent
                DynamicSystemPromptMiddleware(),     # 5. inject files into prompt
                DynamicModelMiddleware(),            # 6. swap model per request
                HarmfulShortCircuitMiddleware(),  # 7. hardcoded refusal, no LLM call
                SingleToolCallGuardMiddleware(),  # 8. enforce one tool call per turn
                ModelRetryMiddleware(             # 9. retry on transient LLM errors
                    max_retries=settings.ai.max_llm_call_retries,
                    on_failure="error",
                ),
                ModelCallLimitMiddleware(         # 10. enforce iteration cap
                    run_limit=max_iterations,
                    exit_behavior="end",
                ),
                PIIMiddleware(                    # 11. redact UUIDs from LLM output
                    "uuid",
                    detector=r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                    strategy="redact",
                    apply_to_input=False,
                    apply_to_output=True,
                ),
                BackgroundJobMiddleware(),        # 12. stop loop after bg job scheduled
                ToolExecutionMiddleware(self),    # 13. run tools + set task_scheduled
            ]

            # Checkpointer
            connection_pool = await get_async_pg_pool()
            if connection_pool:
                checkpointer = ResilientPostgresSaver(connection_pool)
                await checkpointer.setup()
            else:
                checkpointer = None
                if not settings.is_production_like:
                    raise Exception("Connection pool initialization failed")

            graph = create_agent(
                model=base_llm,
                tools=self.tools,
                # System prompt is overridden per-call by DynamicSystemPromptMiddleware,
                # but we provide a static fallback here so the agent has context when
                # middleware hasn't run yet (e.g. first token estimation).
                system_prompt=DynamicSystemPromptMiddleware._render_analyst_prompt("None"),
                middleware=middleware,
                state_schema=AppState,
                checkpointer=checkpointer,
                name=f"{settings.app.project_name}_agent",
            )

            self._checkpointer = checkpointer
            logger.info(
                "graph_created",
                graph_name=f"{settings.app.project_name} Agent",
                environment=settings.ENVIRONMENT.value,
            )
            return graph

        except Exception as e:
            logger.error(
                "graph_creation_failed",
                error=str(e),
                environment=settings.ENVIRONMENT.value,
            )
            if settings.is_production_like:
                logger.warning("continuing_without_graph")
                return None
            raise

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def _get_graph_state(self, session_id: str):
        await self._ensure_graph()
        try:
            return await self._graph.aget_state(
                config={"configurable": {"thread_id": str(session_id)}}
            )
        except Exception as e:
            logger.error("get_graph_state_failed", error=str(e), session_id=session_id)
            return None

    async def delete_thread(self, session_id: str) -> None:
        """Delete all persisted checkpoints for a thread and reset graph state."""
        await self._ensure_graph()
        if not self._checkpointer:
            logger.warning("delete_thread_unavailable", session_id=session_id)
            return

        try:
            await self._checkpointer.adelete_thread(str(session_id))
        except Exception as e:
            logger.warning("delete_thread_failed", session_id=session_id, error=str(e))

    def _build_invoke_input(self, message: HumanMessage, context: AgentContext) -> dict:
        """Shared input dict for invoke / stream."""
        return {
            "messages": message,
            "session_id": str(context.session_id),
            "user_id": context.user_id,
            "files": context.files_str,
            "selected_provider": context.selected_provider.value if context.selected_provider else None,
            "is_manual_invocation": context.is_manual_invocation,
            "task_scheduled": False,
        }

    async def get_response(
        self, message: HumanMessage, context: AgentContext
    ) -> list[dict]:
        """Invoke the graph synchronously and return the final messages list."""
        await self._ensure_graph()
        config = self._build_run_config(context)
        try:
            response = await self._graph.ainvoke(
                self._build_invoke_input(message, context), config
            )
            return response["messages"]
        except Exception as e:
            logger.error(f"Error getting response: {e}")
            raise

    async def get_stream_response(
        self,
        message: HumanMessage,
        context: AgentContext,
    ) -> AsyncGenerator[EventEnvelope, None]:
        """Stream graph events as SSE-ready EventEnvelope objects."""
        from langgraph.errors import GraphRecursionError
        
        await self._ensure_graph()
        session_id = str(context.session_id)
        user_id = str(context.user_id) if context.user_id is not None else None

        # Detect if this stream is resuming from a background task
        resume_task_id: str | None = None
        if isinstance(message, HumanMessage):
            task_id = (getattr(message, "additional_kwargs", {}) or {}).get("task_id")
            if task_id is not None:
                resume_task_id = str(task_id)

        visible_response_started = False

        try:
            await self._ensure_graph()
            config = self._build_run_config(context)
            async for mode, chunk in self._graph.astream(
                self._build_invoke_input(message, context),
                config,
                stream_mode=["messages", "updates", "custom"],
            ):
                    ts = datetime.now(timezone.utc).isoformat()
                    try:
                    # --------------------------------------------------------
                    # Token streaming
                    # --------------------------------------------------------
                        if mode == "messages":
                            msg_chunk, metadata = chunk

                            # Skip internal router token events.
                            tags = metadata.get("tags") or []
                            if (
                                "agent_router" in tags
                                or metadata.get("internal_call") == "router"
                            ):
                                continue

                            if isinstance(msg_chunk, AIMessageChunk):
                                display_content, reasoning_content = (
                                    self._normalize_chunk_content(msg_chunk.content)
                                )
                                run_id = getattr(msg_chunk, "id", None)

                                if display_content:
                                    if resume_task_id and not visible_response_started:
                                        visible_response_started = True
                                        yield EventEnvelope(
                                            event_type=EventType.AGENT_VISIBLE_RESPONSE_STARTED,
                                            data={
                                                "task_id": resume_task_id,
                                                "created_at": ts,
                                            },
                                            session_id=session_id,
                                            user_id=user_id,
                                        )
                                    # Shallow copy to avoid mutating cached chunk content
                                    msg_event = msg_chunk.model_copy(
                                        update={"content": display_content}
                                    )
                                    yield EventEnvelope(
                                        event_type=EventType.CHAT_MODEL_STREAM,
                                        data={
                                            "run_id": run_id,
                                            "chunk": msg_event,
                                            "created_at": ts,
                                        },
                                        session_id=session_id,
                                        user_id=user_id,
                                    )

                    # --------------------------------------------------------
                    # Node update events
                    # create_agent (langchain.agents.factory) names the LLM
                    # node "model", not "{project_name}_agent".
                    # --------------------------------------------------------
                        elif mode == "updates":
                        # LLM response → meta + tool-start events
                        # For normal responses, the update is under "model".
                        # For small-talk (jump_to="end"), LangGraph emits the
                        # state update under a different key — scan all keys.
                            agent_update = chunk.get("model") or next(
                                (
                                    v for v in chunk.values()
                                    if isinstance(v, dict)
                                    and any(
                                        getattr(m, "additional_kwargs", {}).get("is_custom_response")
                                        for m in (v.get("messages") or [])
                                        if hasattr(m, "additional_kwargs")
                                    )
                                ),
                                None,
                            )
                            if agent_update:
                                agent_msgs = agent_update.get("messages", [])
                                agent_msg = agent_msgs[0] if agent_msgs else None
                                if agent_msg:
                                    kwargs = getattr(agent_msg, "additional_kwargs", None) or {}
                                    if not kwargs.get("is_custom_response"):
                                        yield EventEnvelope(
                                            event_type=EventType.ANALYST_META,
                                            data={
                                                "additional_kwargs": kwargs,
                                                "selected_model": kwargs.get("selected_model"),
                                                "routing_category": kwargs.get("routing_category"),
                                                "routing_reasoning": kwargs.get("routing_reasoning"),
                                                "created_at": ts,
                                            },
                                            session_id=session_id,
                                            user_id=user_id,
                                        )
                                    else:
                                        content = getattr(agent_msg, "content", "")
                                        words = content.split(" ")
                                        for idx, word in enumerate(words):
                                            chunk_text = word if idx == 0 else f" {word}"
                                            chunk_msg = AIMessageChunk(
                                                content=chunk_text,
                                                id=getattr(agent_msg, "id", None),
                                                additional_kwargs=kwargs
                                            )
                                            yield EventEnvelope(
                                                event_type=EventType.CHAT_MODEL_STREAM,
                                                data={
                                                    "run_id": getattr(agent_msg, "id", None),
                                                    "chunk": chunk_msg,
                                                    "created_at": ts,
                                                },
                                                session_id=session_id,
                                                user_id=user_id,
                                            )
                                            await asyncio.sleep(0.02)

                                    for tc in getattr(agent_msg, "tool_calls", None) or []:
                                        if resume_task_id and not visible_response_started:
                                            visible_response_started = True
                                            yield EventEnvelope(
                                                event_type=EventType.AGENT_VISIBLE_RESPONSE_STARTED,
                                                data={
                                                    "task_id": resume_task_id,
                                                    "created_at": ts,
                                                },
                                                session_id=session_id,
                                                user_id=user_id,
                                            )
                                        yield EventEnvelope(
                                            event_type=EventType.TOOL_START,
                                            data={
                                                "id": tc["id"],
                                                "name": tc.get("name"),
                                                "input": tc.get("args"),
                                                "created_at": ts,
                                            },
                                            session_id=session_id,
                                            user_id=user_id,
                                        )

                        # Tool result → tool-end events
                            if "tools" in chunk:
                                tools_update = chunk["tools"]
                                tool_msgs = tools_update.get("messages", [])

                                for tool_msg in tool_msgs:
                                    if not isinstance(tool_msg, ToolMessage):
                                        continue
                                    call_id = getattr(tool_msg, "tool_call_id", None)
                                    if call_id:
                                        yield EventEnvelope(
                                            event_type=EventType.TOOL_END,
                                            data={
                                                "name": tool_msg.name,
                                                "tool_call_id": call_id,
                                                "output": tool_msg.content,
                                                "created_at": ts,
                                            },
                                            session_id=session_id,
                                            user_id=user_id,
                                        )

                            # Background-task completion is published by the task
                            # service. Inline tool completion should stay inside the
                            # current assistant turn instead of impersonating a task event.

                    # --------------------------------------------------------
                    # Custom events (emitted via stream_writer inside tools)
                    # --------------------------------------------------------
                        elif mode == "custom":
                            if isinstance(chunk, dict):
                                chunk["created_at"] = ts
                            yield EventEnvelope(
                                event_type=EventType.CUSTOM_EVENT,
                                data=chunk,
                                session_id=session_id,
                                user_id=user_id,
                            )

                    except (asyncio.CancelledError, GeneratorExit):
                        raise
                    except Exception as event_error:
                        logger.error(
                            "Error processing events",
                            error=str(event_error),
                            session_id=context.session_id,
                        )
                        continue
                    except (asyncio.CancelledError, GeneratorExit):
                        raise
                    except Exception as event_error:
                        logger.error(
                            "Error processing events",
                            error=str(event_error),
                            session_id=context.session_id,
                        )
                        continue

        except GraphRecursionError as e:
            logger.error(
                "Graph recursion error", error=str(e), session_id=context.session_id
            )
            yield EventEnvelope(
                event_type=EventType.ERROR,
                data={
                    "message": "The system stopped processing due to an internal issue.",
                    "code": "RECURSION_ERROR",
                    "session_id": session_id,
                },
                session_id=session_id,
                user_id=user_id,
            )
        except Exception as e:
            classified_db_error = is_db_connection_error(e)
            logger.error(
                "Error in stream processing",
                error=str(e),
                session_id=context.session_id,
                classified_db_connection_error=classified_db_error,
            )
            error_code = "DB_STREAM_DISCONNECT" if classified_db_error else "STREAM_ERROR"
            error_message = (
                "A transient database connection issue interrupted the response. Please retry."
                if classified_db_error
                else user_friendly_error_msg
            )
            yield EventEnvelope(
                event_type=EventType.ERROR,
                data={
                    "message": error_message,
                    "code": error_code,
                    "session_id": session_id,
                },
                session_id=session_id,
                user_id=user_id,
            )
