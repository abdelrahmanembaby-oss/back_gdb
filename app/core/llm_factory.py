from typing import Any, Dict, Optional
from langchain.chat_models import init_chat_model
from app.core.config import settings, Environment
from app.schemas.agent import LLMProvider
from app.core.logging import logger
from app.constants.ai import DEFAULT_LLM_TEMPERATURE


async def get_llm(
    model_str: Optional[str] = None,
    prompt_name: Optional[str] = None,
    temperature: Optional[float] = None,
    **override_kwargs,
) -> Any:
    """Centralized factory to instantiate LLMs with environment-based settings.

    Args:
        model_str: Model identifier (e.g. 'openai:gpt-4o'). Defaults to ai.default_model.
        prompt_name: Optional name of prompt context (for logging).
        temperature: Manual temperature override.
        **override_kwargs: Any other LangChain init_chat_model params.
    """
    from app.services.config_service import config_service

    # 1. Resolve Model and Provider
    if not model_str:
        model_str = config_service.get("ai.default_model", "openai:gpt-4o")

    try:
        if ":" in model_str:
            p_str, m_str = model_str.split(":", 1)
            provider = LLMProvider(p_str)
            model = m_str
        else:
            provider = LLMProvider.OPENAI
            model = model_str
    except Exception:
        logger.warning(f"llm_factory_parse_failed: {model_str}, falling back to OpenAI")
        provider = LLMProvider.OPENAI
        model = "gpt-4o"

    # 2. Resolve Hyperparameters (Prompt vs Env vs System)
    resolved_params: Dict[str, Any] = {
        "temperature": DEFAULT_LLM_TEMPERATURE,
        "max_tokens": 16384,
    }

    # 3. Apply explicit manual overrides
    if temperature is not None:
        resolved_params["temperature"] = temperature

    model_kwargs = dict(override_kwargs.pop("model_kwargs", {}) or {})
    if "parallel_tool_calls" in override_kwargs:
        model_kwargs["parallel_tool_calls"] = override_kwargs.pop("parallel_tool_calls")

    resolved_params.update(override_kwargs)
    if model_kwargs:
        resolved_params["model_kwargs"] = model_kwargs

    # 4. Provider-specific infrastructure settings
    provider_kwargs = {}
    if provider == LLMProvider.GOOGLE:
        # Gemini 2.5 Pro series cannot disable thinking; include_thoughts=False
        # causes it to strip ALL output (thinking + text), resulting in empty
        # AIMessage responses that silently terminate the agent loop.
        # Use include_thoughts=True and filter thinking blocks in the stream layer.
        provider_kwargs["include_thoughts"] = True
    elif provider == LLMProvider.OPENAI:
        if any(model.startswith(p) for p in ("o1", "o3", "o4", "gpt-5")):
            provider_kwargs["reasoning"] = {"effort": "low", "summary": "auto"}
            resolved_params.pop("temperature", None)

    logger.info(
        "llm_factory_instantiating",
        model=f"{provider.value}:{model}",
        temperature=resolved_params.get("temperature"),
        prompt_context=prompt_name,
    )

    return init_chat_model(
        model=f"{provider.value}:{model}", **provider_kwargs, **resolved_params
    )
