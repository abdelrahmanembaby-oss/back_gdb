"""Tool Generation Agent for LangChain tool creation with conversation memory
using ToolStrategy-based structured output.
"""

from pathlib import Path
from typing import Optional
from uuid import UUID

import aiosqlite
from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from app.core.prompts.tool_generation import build_tool_generation_system_prompt
from app.schemas.dev import ToolGenerationResult
from app.core.llm_factory import get_llm
import tempfile


def _ensure_aiosqlite_is_alive() -> None:
    """Patch for environments where aiosqlite.Connection.is_alive is missing.
    LangGraph expects this attribute.
    """
    if hasattr(aiosqlite.Connection, "is_alive"):
        return

    def is_alive_patch(self) -> bool:
        return True

    aiosqlite.Connection.is_alive = is_alive_patch


_ensure_aiosqlite_is_alive()


class ToolGenerationAgent:
    """Agent for generating LangChain tools with conversation memory."""

    def __init__(self, temperature: float = 0.3):
        self.temperature = temperature
        self.checkpoint_path = self._get_checkpoint_path()
        self._checkpointer_cm: Optional[AsyncSqliteSaver] = None
        self.checkpointer: Optional[AsyncSqliteSaver] = None

    def _get_checkpoint_path(self) -> Path:
        cache_dir = Path(tempfile.gettempdir())
        return cache_dir / "tool_generation_checkpoints.sqlite"

    async def startup(self) -> None:
        """Open the async SQLite checkpointer."""
        if self.checkpointer is not None:
            return

        self._checkpointer_cm = AsyncSqliteSaver.from_conn_string(str(self.checkpoint_path))
        self.checkpointer = await self._checkpointer_cm.__aenter__()

    async def aclose(self) -> None:
        """Close the async SQLite checkpointer."""
        if self._checkpointer_cm is None:
            return

        await self._checkpointer_cm.__aexit__(None, None, None)
        self._checkpointer_cm = None
        self.checkpointer = None

    async def _get_available_tools_context(self) -> str:
        """Fetch all approved tools to provide context for reuse, including return signatures."""
        from app.core.tool_registry import load_all_tools_from_db
        from app.core.agents.tools.internal import INTERNAL_TOOL_STORE

        try:
            tools = await load_all_tools_from_db()
            if not tools:
                return "No tools currently available."

            lines = []
            for t in tools:
                # 1. Get arguments
                args = t.args_schema.model_json_schema().get("properties", {}) if t.args_schema else {}
                arg_str = ", ".join([f"{k}" for k in args.keys()])

                # 2. Try to find the full docstring for return info
                # We check the internal store first as it has the original docstring
                doc = ""
                internal_entry = INTERNAL_TOOL_STORE.get(t.name)
                if internal_entry:
                    doc = internal_entry.get("doc") or ""
                else:
                    # Fallback to the tool's own description
                    doc = t.description

                # 3. Extract the 'Returns' section if it exists
                returns_section = "Returns a ToolResult (dict with 'message' and 'payload')."
                if "Returns:" in doc:
                    returns_section = doc.split("Returns:")[1].split("Args:")[0].strip()
                elif "payload=" in doc:
                    # Heuristic for finding payload structure
                    returns_section = "Returns payload with keys: " + doc.split("payload=")[1].split(")")[0]

                lines.append(f"- **{t.name}**\n  - Description: {t.description}\n  - Args: {arg_str}\n  - Returns: {returns_section}")

            return "\n".join(lines)
        except Exception as e:
            return f"Error fetching tools context: {e}"

    async def _build_agent(self, temperature: float):
        if self.checkpointer is None:
            raise RuntimeError("ToolGenerationAgent is not initialized. Call startup() first.")

        # 🚀 Use factory for instantiation with prompt-specific rules
        llm = await get_llm(prompt_name="tool_generator", temperature=temperature)

        tools_context = await self._get_available_tools_context()
        system_prompt = await build_tool_generation_system_prompt(available_tools=tools_context)

        return create_agent(
            llm,
            system_prompt=system_prompt,
            checkpointer=self.checkpointer,
            response_format=ToolStrategy(ToolGenerationResult),
        )

    async def generate_tool(
        self,
        user_prompt: str,
        thread_id: str,
        user_id: UUID,
        temperature: Optional[float] = None,
    ) -> ToolGenerationResult:
        """Generate a LangChain tool based on user prompt.

        Args:
            user_prompt: Description or code to convert into a LangChain tool
            thread_id: Thread ID used for conversation memory
            temperature: Optional override for LLM temperature

        Returns:
            ToolGenerationResult
        """
        agent = await self._build_agent(temperature if temperature is not None else self.temperature)

        result = await agent.ainvoke(
            {"messages": [{"role": "user", "content": user_prompt}]},
            config={"configurable": {"thread_id": thread_id},
                    "metadata": {"user_id": str(user_id)},},

        )

        structured = result.get("structured_response")

        if isinstance(structured, ToolGenerationResult):
            return structured

        raise RuntimeError("Structured output missing or invalid. " "LLM did not return ToolGenerationResult.")
