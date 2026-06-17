# llm_usage_service.py

from app.models.llm_usage import LLMUsageLog
from app.services.database import database_service
from app.constants.llm_pricing import calculate_cost

async def write_usage_log(
    user_id,
    session_id,
    model,
    routing_category,
    input_tokens,
    output_tokens,
    cached_tokens,
    messages,
    call_type: str,
    provider=None,
):
    try:
        total_tokens = input_tokens + output_tokens

        cost = calculate_cost(
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_tokens=cached_tokens,
                 )

        prompt_preview = None
        if messages:
            for msg in reversed(messages):
                if getattr(msg, "type", "") == "human":
                    prompt_preview = str(msg.content)[:500]
                    break
                if isinstance(msg, dict) and msg.get("role") == "user":
                    prompt_preview = str(msg.get("content", ""))[:500]
                    break

        async with database_service.session_maker() as db:
            log = LLMUsageLog(
                user_id=user_id,
                session_id=session_id,
                model=model,
                provider=provider or (model.split(":")[0] if ":" in model else "unknown"),
                routing_category=routing_category,
                call_type=call_type,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_tokens=cached_tokens,
                total_tokens=total_tokens,
                cost_usd=cost,
                prompt_preview=prompt_preview,
            )

            db.add(log)
            await db.commit()

    except Exception as e:
        # NEVER break main flow
        from app.core.logging import logger
        logger.error("llm_usage_write_failed", error=str(e))