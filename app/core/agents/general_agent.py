"""UtilityAgent for handling one-off LLM helper tasks."""

from typing import Optional
from uuid import UUID
from langchain_core.messages import SystemMessage, HumanMessage
from app.core.config import settings
from app.schemas.agent import LLMProvider
from app.core.prompts import session_name_system_prompt
from app.schemas.general import SessionNameResponse
from app.utils.langfuse_usage import get_langfuse_handler
from app.core.llm_factory import get_llm
from app.services.llm_usage_service import write_usage_log

class GeneralAgent:
    """Provides utility functions powered by LLMs (no workflow/graph)."""

    def __init__(self, provider: Optional[LLMProvider] = None, model: Optional[str] = None):
        if not provider or not model:
            self.model_str = "openai:gpt-4o-mini"
        else:
            self.model_str = f"{provider.value}:{model}"


    async def generate_session_name(
        self,
        user_prompt: str,
        user_id: Optional[UUID] = None,
        session_id: Optional[str] = None,
        user_name: Optional[str] = None,
        user_email: Optional[str] = None,
          ) -> str:

        llm = await get_llm(model_str=self.model_str, prompt_name="session_name_gen")
        structured_llm = llm.with_structured_output(
            SessionNameResponse,
            include_raw=True
           )

        messages = [
           SystemMessage(content=session_name_system_prompt),
           HumanMessage(content=user_prompt),
    ]

        langfuse_handler = get_langfuse_handler()

        _user_id_str = str(user_id) if user_id else None

        config = {
          "callbacks": [langfuse_handler],  #  important
          "metadata": {
            "user_id": _user_id_str,
            "session_id": session_id,
            "langfuse_user_id": _user_id_str,
            "langfuse_session_id": session_id,
            "user_name": user_name,
            "user_email": user_email,
            "environment": settings.ENVIRONMENT.value,
            "feature": "session_name_generation",
            "model": self.model_str,
        },
    }

        response = await structured_llm.ainvoke(messages, config=config)
        raw = response.get("raw")

        #  Extract token usage safely
        usage = getattr(raw, "response_metadata", {}).get("token_usage", {})
        input_tokens = usage.get("prompt_tokens", 0)
        output_tokens = usage.get("completion_tokens", 0)
        cached_tokens = usage.get("cached_tokens", 0)

        #  Fire-and-forget logging (DO NOT block main flow)
        try:
           await write_usage_log(
             user_id=_user_id_str,
             session_id=session_id,
             model=self.model_str,
             routing_category="utility",
             input_tokens=input_tokens,
             output_tokens=output_tokens,
             cached_tokens=cached_tokens,
             messages=messages,
             call_type="session_name_generation",
        )
        except Exception:
          pass  # extra safety (your logger already handles it)

        return response["parsed"].name