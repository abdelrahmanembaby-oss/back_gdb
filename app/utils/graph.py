"""This file contains the graph utilities for the application."""

import ast
import json
from langchain_core.messages import BaseMessage
import logging

logger = logging.getLogger(__name__)


def _try_parse_content_list(content: str) -> list | None:
    """Parse a stringified list back into a Python list.

    Handles both JSON format (double quotes) and Python repr format (single
    quotes). The latter occurs when str() is called on a list of dicts, which
    can happen during checkpoint serialization for gpt-5.x responses API output.
    """
    try:
        parsed = json.loads(content)
        if isinstance(parsed, list):
            return parsed
    except (json.JSONDecodeError, ValueError):
        pass
    try:
        parsed = ast.literal_eval(content)
        if isinstance(parsed, list):
            return parsed
    except (ValueError, SyntaxError):
        pass
    return None


def process_messages(messages: list[BaseMessage]) -> list[dict]:
    """Process a list of messages for frontend consumption."""
    processed_list = []

    for msg in messages:
        content = getattr(msg, "content", None)

        # Guard: gpt-5.x responses API can leave content as a stringified list
        # in the checkpoint (json format or Python repr with single quotes).
        # Re-parse so the block-stripping logic below runs correctly.
        if isinstance(content, str) and content.startswith("["):
            parsed = _try_parse_content_list(content)
            if parsed is not None:
                content = parsed
        reasoning = None
        if isinstance(content, list):
            text_parts = []
            reasoning_parts = []
            for part in content:
                if isinstance(part, str):
                    text_parts.append(part)
                elif isinstance(part, dict):
                    part_type = part.get("type", "")
                    if part_type in ("reasoning", "thinking"):
                        raw = part.get("text") or part.get("thinking") or part.get("summary") or ""
                        if isinstance(raw, list):
                            reasoning_parts.append("".join(s.get("text", "") for s in raw if isinstance(s, dict)))
                        elif isinstance(raw, str):
                            reasoning_parts.append(raw)
                        continue
                    if part_type == "function_call":
                        continue
                    text = part.get("text")
                    if text:
                        text_parts.append(text)
            content = "".join(text_parts)
            if reasoning_parts:
                reasoning = "".join(reasoning_parts)

        additional_kwargs = getattr(msg, "additional_kwargs", {}).copy()
        selected_model = additional_kwargs.get("selected_model")
        routing_category = additional_kwargs.get("routing_category")
        routing_reasoning = additional_kwargs.get("routing_reasoning")

        processed_list.append(
            {
                "id": getattr(msg, "id", None),
                "type": getattr(msg, "type", None),
                "content": content,
                "reasoning": reasoning,
                "selected_model": selected_model,
                "routing_category": routing_category,
                "routing_reasoning": routing_reasoning,
                "additional_kwargs": additional_kwargs,
                "tool_calls": getattr(msg, "tool_calls", None),
                "tool_call_id": getattr(msg, "tool_call_id", None),
                "name": getattr(msg, "name", None),
            }
        )

    return processed_list
