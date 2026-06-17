from datetime import datetime, timezone
import json
import logging
import csv
import tempfile
from uuid import UUID
from typing import Optional
from app.services.database import database_service
from langfuse import Langfuse
from langfuse.langchain import CallbackHandler as LangfuseCallbackHandler
from app.core.config import settings
from app.schemas.dev import (
    LLMUsageDaySummary,
    LLMUsagePromptItem,
    LLMUsageRangeReportItem,
    LLMUsageRangeReportRequest,
    LLMUsageRangeReportResponse,
    LLMUsageSessionListItem,
    LLMUsageSessionListRequest,
    LLMUsageSessionListResponse,
    LLMUsageSessionPromptItem,
    LLMUsageSessionPromptsRequest,
    LLMUsageSessionPromptsResponse,
    LLMUsageSessionSummary,
)

logger = logging.getLogger(__name__)
db_service = database_service
def get_client() -> Langfuse:
    return Langfuse(
        public_key=settings.LANGFUSE_PUBLIC_KEY,
        secret_key=settings.LANGFUSE_SECRET_KEY,
        base_url=settings.LANGFUSE_BASE_URL,
        timeout=settings.LANGFUSE_TIMEOUT,
    )

def get_langfuse_handler() -> Optional[LangfuseCallbackHandler]:
    """Return a configured LangfuseCallbackHandler or None if credentials missing."""
    if not settings.LANGFUSE_PUBLIC_KEY or not settings.LANGFUSE_SECRET_KEY:
        return None
    try:
        return LangfuseCallbackHandler(
        )
    except Exception as e:
        logger.error("langfuse_handler_init_failed", exc_info=True)
        return None

def _extract_model(observation) -> str:
    """Extract model name from observation safely."""
    # Primary field
    if getattr(observation, "model", None):
        return observation.model

    # Sometimes stored as version
    if getattr(observation, "version", None):
        return observation.version

    # Check metadata
    metadata = getattr(observation, "metadata", None)
    if isinstance(metadata, dict):
        if metadata.get("model"):
            return str(metadata.get("model"))
        if metadata.get("llm_model"):
            return str(metadata.get("llm_model"))

    # Check input payload
    raw_input = getattr(observation, "input", None)
    if isinstance(raw_input, dict):
        if raw_input.get("llm_model"):
            return str(raw_input.get("llm_model"))

    # fallback
    return "unknown"


def _build_range_report_sync(
    payload: LLMUsageRangeReportRequest,
    users_map: dict,
    start: datetime,
    end: datetime,
) -> LLMUsageRangeReportResponse:
    client = get_client()
    target_users = set(payload.users or [])
    if payload.user_id:
        target_users.add(payload.user_id)
    query_user_id = str(list(target_users)[0]) if len(target_users) == 1 else None
    valid_providers = set(p.lower() for p in payload.providers) if payload.providers else None

    page = 1
    limit = 100
    totals_by_user: dict[Optional[int], dict[str, object]] = {}

    while True:
        observations = client.api.observations.get_many(
            type="GENERATION",
            user_id=query_user_id,
            from_start_time=start,
            to_start_time=end,
            limit=limit,
            page=page,
        )

        for obs in observations.data:
            user_id = _extract_user_id(obs, None)
            user_id_str = str(user_id) if user_id else None
            if not user_id_str or user_id_str not in users_map:
                continue
            if target_users and len(target_users) > 1 and user_id not in target_users:
                continue
            if target_users and not query_user_id and user_id not in target_users:
                continue

            user_info = users_map[user_id_str]
            model_key = obs.model or obs.version or "unknown"

            if valid_providers:
                if _infer_provider(model_key) not in valid_providers:
                    continue

            input_tokens, output_tokens, cached_tokens, total_tokens = _extract_usage_tokens(obs)
            cost_usd = _extract_total_cost(obs)
            started_at = _extract_start_time(obs)
            day_key = started_at.date().isoformat() if started_at else None

            user_bucket = totals_by_user.setdefault(user_id, {
                "input_tokens": 0, "output_tokens": 0, "cached_tokens": 0,
                "total_tokens": 0, "total_cost_usd": 0.0,
                "by_model": {}, "by_tool": {}, "by_day": {}, "by_session": {},
            })

            for tool_name in _extract_tool_calls(obs):
                user_bucket["by_tool"][tool_name] = user_bucket["by_tool"].get(tool_name, 0) + 1

            user_bucket["input_tokens"] += input_tokens
            user_bucket["output_tokens"] += output_tokens
            user_bucket["cached_tokens"] += cached_tokens
            user_bucket["total_tokens"] += total_tokens
            user_bucket["total_cost_usd"] += cost_usd
            user_bucket["by_model"][model_key] = user_bucket["by_model"].get(model_key, 0.0) + cost_usd

            if day_key:
                day_bucket = user_bucket["by_day"].setdefault(day_key, {
                    "total_cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0,
                    "cached_tokens": 0, "total_tokens": 0, "by_model": {},
                })
                day_bucket["total_cost_usd"] += cost_usd
                day_bucket["input_tokens"] += input_tokens
                day_bucket["output_tokens"] += output_tokens
                day_bucket["cached_tokens"] += cached_tokens
                day_bucket["total_tokens"] += total_tokens
                day_bucket["by_model"][model_key] = day_bucket["by_model"].get(model_key, 0.0) + cost_usd

                obs_session_id = _extract_session_id(obs) or "unknown_session"
                session_bucket = user_bucket["by_session"].setdefault(obs_session_id, {
                    "session_start_date": started_at.isoformat() if started_at else None,
                    "total_cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0,
                    "cached_tokens": 0, "total_tokens": 0, "prompt_count": 0, "models": {},
                })
                session_bucket["total_cost_usd"] += cost_usd
                session_bucket["input_tokens"] += input_tokens
                session_bucket["output_tokens"] += output_tokens
                session_bucket["cached_tokens"] += cached_tokens
                session_bucket["total_tokens"] += total_tokens

                prompt_text, prompt_truncated, prompt_created_at, _ = _extract_last_user_prompt(obs, started_at=started_at)
                if not prompt_text:
                    continue

                model_name = _extract_model(obs)
                model_bucket = session_bucket["models"].setdefault(model_name, {
                    "prompts": [], "input_tokens": 0, "output_tokens": 0,
                    "cached_tokens": 0, "total_tokens": 0, "total_cost_usd": 0.0,
                })
                model_bucket["input_tokens"] += input_tokens
                model_bucket["output_tokens"] += output_tokens
                model_bucket["cached_tokens"] += cached_tokens
                model_bucket["total_tokens"] += total_tokens
                model_bucket["total_cost_usd"] += cost_usd
                model_bucket["prompts"].append({
                    "started_at": started_at,
                    "prompt": prompt_text,
                    "prompt_truncated": prompt_truncated,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cached_tokens": cached_tokens,
                    "total_tokens": total_tokens,
                    "cost_usd": cost_usd,
                })
                session_bucket["prompt_count"] += 1

        if len(observations.data) < limit:
            break
        page += 1

    items = []
    for user_id, data in totals_by_user.items():
        user_info = users_map.get(str(user_id), {})
        items.append(LLMUsageRangeReportItem(
            user_id=user_id,
            user_name=user_info.get("name"),
            user_email=user_info.get("email"),
            input_tokens=data["input_tokens"],
            output_tokens=data["output_tokens"],
            cached_tokens=data["cached_tokens"],
            total_tokens=data["total_tokens"],
            total_cost_usd=data["total_cost_usd"],
            by_model=data["by_model"],
            by_tool=data["by_tool"],
            by_day={k: LLMUsageDaySummary(**v) for k, v in data["by_day"].items()},
            by_session={k: LLMUsageSessionSummary(**v) for k, v in data["by_session"].items()},
        ))

    return LLMUsageRangeReportResponse(items=items, start_date=start, end_date=end)


async def build_range_langfuse_report(payload: LLMUsageRangeReportRequest) -> LLMUsageRangeReportResponse:
    from anyio import to_thread
    start = _normalize_datetime(payload.start_date)
    end = _normalize_datetime(payload.end_date)
    if end <= start:
        raise ValueError("end_date must be after start_date")
    users_map = await db_service.get_all_users_map()
    users_map = {str(k): v for k, v in users_map.items()}
    return await to_thread.run_sync(lambda: _build_range_report_sync(payload, users_map, start, end))

def _infer_provider(model_name: str) -> str:
    """Infer provider from model name."""
    m = model_name.lower()
    if any(k in m for k in ["gpt", "dall-e", "text-embedding", "openai"]):
        return "openai"
    if any(k in m for k in ["gemini", "bison", "google"]):
        return "google" # or gemini
    if any(k in m for k in ["claude", "anthropic"]):
        return "anthropic"
    if any(k in m for k in ["mistral"]):
        return "mistral"
    if any(k in m for k in ["llama", "meta"]):
        return "meta"
    return "other"



def build_session_summaries(payload: LLMUsageSessionListRequest) -> LLMUsageSessionListResponse:
    start = _normalize_datetime(payload.start_date)
    end = _normalize_datetime(payload.end_date)
    if end <= start:
        raise ValueError("end_date must be after start_date")

    client = get_client()
    session_groups = _group_observations_by_prompt(
        client,
        user_id=payload.user_id,
        start=start,
        end=end,
        session_id=None,
    )

    summaries: list[LLMUsageSessionListItem] = []
    for session_id, prompt_groups in session_groups.items():
        totals = _summarize_prompt_groups(prompt_groups)
        summaries.append(
            LLMUsageSessionListItem(
                session_id=session_id,
                prompt_count=totals["prompt_count"],
                total_cost_usd=totals["total_cost_usd"],
                input_tokens=totals["input_tokens"],
                output_tokens=totals["output_tokens"],
                cached_tokens=totals["cached_tokens"],
                total_tokens=totals["total_tokens"],
                last_activity_at=totals["last_activity_at"],
            )
        )

    summaries.sort(
        key=lambda item: item.last_activity_at or datetime.min.replace(tzinfo=timezone.utc), reverse=True
    )
    total = len(summaries)
    start_index = (payload.page - 1) * payload.page_size
    end_index = start_index + payload.page_size

    return LLMUsageSessionListResponse(
        items=summaries[start_index:end_index],
        total=total,
        page=payload.page,
        page_size=payload.page_size,
        start_date=start,
        end_date=end,
    )


def build_session_prompts(payload: LLMUsageSessionPromptsRequest) -> LLMUsageSessionPromptsResponse:
    start = _normalize_datetime(payload.start_date)
    end = _normalize_datetime(payload.end_date)
    if end <= start:
        raise ValueError("end_date must be after start_date")

    client = get_client()
    session_groups = _group_observations_by_prompt(
        client,
        user_id=payload.user_id,
        start=start,
        end=end,
        session_id=payload.session_id,
    )
    prompt_groups = session_groups.get(payload.session_id, {})
    prompt_items = list(prompt_groups.values())

    prompt_items.sort(
        key=lambda item: item.get("prompt_created_at") or item.get("last_seen") or start,
        reverse=True,
    )
    total = len(prompt_items)
    start_index = (payload.page - 1) * payload.page_size
    end_index = start_index + payload.page_size

    items = [
        LLMUsageSessionPromptItem(
            prompt=prompt["prompt"],
            prompt_truncated=prompt["prompt_truncated"],
            prompt_created_at=prompt.get("prompt_created_at"),
            total_cost_usd=prompt["total_cost_usd"],
            input_tokens=prompt["input_tokens"],
            output_tokens=prompt["output_tokens"],
            cached_tokens=prompt["cached_tokens"],
            total_tokens=prompt["total_tokens"],
            by_model=prompt["by_model"],
        )
        for prompt in prompt_items[start_index:end_index]
    ]

    return LLMUsageSessionPromptsResponse(
        items=items,
        total=total,
        page=payload.page,
        page_size=payload.page_size,
        session_id=payload.session_id,
        start_date=start,
        end_date=end,
    )


def _extract_tool_calls(observation) -> list[str]:
    """
    Extract tool names from a GENERATION observation's tool_calls.
    Returns a list of tool names that were invoked.
    """
    tool_names = []

    # Try direct attribute access first
    tool_calls = getattr(observation, "tool_calls", None)

    # If not found, try dict access
    if tool_calls is None:
        obs_data = observation.dict()
        tool_calls = obs_data.get("tool_calls") or obs_data.get("toolCalls")

    # Also check in output field (some providers put it there)
    if not tool_calls:
        output = getattr(observation, "output", None)
        if output:
            if isinstance(output, dict):
                tool_calls = output.get("tool_calls") or output.get("toolCalls")
            elif isinstance(output, str):
                try:
                    output_parsed = json.loads(output)
                    if isinstance(output_parsed, dict):
                        tool_calls = output_parsed.get("tool_calls") or output_parsed.get("toolCalls")
                except (json.JSONDecodeError, TypeError):
                    pass

    # Also check input field (LangChain often puts it here)
    if not tool_calls:
        input_data = getattr(observation, "input", None)
        if input_data:
            if isinstance(input_data, dict):
                messages = input_data.get("messages")
                if isinstance(messages, list):
                    for msg in messages:
                        if isinstance(msg, dict):
                            msg_tool_calls = msg.get("tool_calls") or msg.get("toolCalls")
                            if msg_tool_calls:
                                tool_calls = msg_tool_calls
                                break

    # Parse tool_calls array
    if tool_calls and isinstance(tool_calls, list):
        for tool_call in tool_calls:
            if isinstance(tool_call, dict):
                # Try different possible field names
                name = (
                    tool_call.get("name")
                    or tool_call.get("function", {}).get("name")
                    or tool_call.get("tool", {}).get("name")
                )
                if name:
                    tool_names.append(str(name))

    return tool_names


def _extract_user_id(obs, fallback_user_id=None):
    # Direct attribute
    if hasattr(obs, "user_id") and obs.user_id:
        return obs.user_id

    # Langfuse dict() structure (IMPORTANT for your test)
    try:
        data = obs.dict()
        if "userId" in data and data["userId"]:
            return int(data["userId"])
    except Exception:
        pass

    #  Metadata
    if hasattr(obs, "metadata") and obs.metadata:
        if "user_id" in obs.metadata:
            return obs.metadata["user_id"]

    # Fallback
    return fallback_user_id



def _extract_session_id(observation) -> Optional[str]:
    metadata = observation.metadata or {}
    if isinstance(metadata, dict):
        for key in ("session_id", "sessionId", "langfuse_session_id", "langfuseSessionId"):
            value = metadata.get(key)
            if value:
                return str(value)
    obs_data = observation.dict()
    obs_meta = obs_data.get("metadata") or {}
    if isinstance(obs_meta, dict):
        for key in ("session_id", "sessionId", "langfuse_session_id", "langfuseSessionId"):
            value = obs_meta.get(key)
            if value:
                return str(value)
    return None


def _extract_start_time(observation) -> Optional[datetime]:
    started_at = getattr(observation, "start_time", None)
    if isinstance(started_at, datetime):
        return _normalize_datetime(started_at)
    obs_data = observation.dict()
    raw = obs_data.get("start_time") or obs_data.get("startTime")
    if isinstance(raw, datetime):
        return _normalize_datetime(raw)
    return None

def _extract_end_time(observation) -> Optional[datetime]:
    ended_at = getattr(observation, "end_time", None)
    if isinstance(ended_at, datetime):
        return _normalize_datetime(ended_at)
    try:
        obs_data = observation.dict()
        raw = obs_data.get("end_time") or obs_data.get("endTime")
        if isinstance(raw, datetime):
            return _normalize_datetime(raw)
    except Exception: pass
    return None

def _extract_usage_tokens(observation) -> tuple[int, int, int, int]:
    """Returns: input_total, output_tokens, input_cached, total_tokens."""
    usage_details = observation.usage_details or {}

    input_uncached = _coerce_int(
        usage_details.get("input")
        or usage_details.get("input_tokens")
        or usage_details.get("inputTokens")
        or usage_details.get("prompt_tokens")
        or usage_details.get("promptTokens")
    )

    input_cached = _coerce_int(
        usage_details.get("input_cache_read")
        or usage_details.get("inputCacheRead")
        or usage_details.get("cache_read")
        or usage_details.get("cacheRead")
    )

    output_tokens = _coerce_int(
        usage_details.get("output")
        or usage_details.get("output_tokens")
        or usage_details.get("outputTokens")
        or usage_details.get("completion_tokens")
        or usage_details.get("completionTokens")
    )

    input_total = input_uncached + input_cached
    total_tokens = _coerce_int(
        usage_details.get("total")
        or usage_details.get("total_tokens")
        or usage_details.get("totalTokens")
    )

    if not total_tokens:
        total_tokens = input_total + output_tokens

    return input_total, output_tokens, input_cached, total_tokens

def _extract_total_cost(observation) -> float:
    cost_details = observation.cost_details or {}
    total_cost = cost_details.get("total")
    if total_cost is not None:
        return float(total_cost or 0)
    usage = observation.usage
    if usage and getattr(usage, "total_cost", None) is not None:
        return float(usage.total_cost or 0)
    return 0.0


def _coerce_int(value: Optional[object]) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _normalize_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _coerce_prompt_text(raw_prompt: object) -> str:
    if isinstance(raw_prompt, str):
        return raw_prompt
    messages = _extract_prompt_messages(raw_prompt)
    if messages:
        prompt_text = _extract_last_user_content(messages)
        if prompt_text:
            return prompt_text
        last_content = _extract_last_content(messages)
        if last_content:
            return last_content
    if isinstance(raw_prompt, dict):
        content = raw_prompt.get("content")
        if content:
            return str(content)
    try:
        return json.dumps(raw_prompt, ensure_ascii=True)
    except (TypeError, ValueError):
        return str(raw_prompt)


def _extract_prompt_messages(raw_prompt: object) -> Optional[list]:
    if isinstance(raw_prompt, list):
        return raw_prompt
    if isinstance(raw_prompt, dict):
        messages = raw_prompt.get("messages")
        if isinstance(messages, list):
            return messages
    return None


def _extract_last_user_content(messages: list) -> Optional[str]:
    for item in reversed(messages):
        if isinstance(item, dict) and item.get("role") == "user" and item.get("content"):
            return str(item.get("content"))
    return None


def _extract_last_content(messages: list) -> Optional[str]:
    for item in reversed(messages):
        if isinstance(item, dict) and item.get("content"):
            return str(item.get("content"))
    return None


def _iter_observations(client: Langfuse, *, user_id: int, start: datetime, end: datetime):
    page = 1
    limit = 100
    while True:
        observations = client.api.observations.get_many(
            type="GENERATION",
            user_id=str(user_id),
            from_start_time=start,
            to_start_time=end,
            limit=limit,
            page=page,
        )
        for obs in observations.data:
            yield obs
        if len(observations.data) < limit:
            break
        page += 1


def _group_observations_by_prompt(
    client: Langfuse,
    *,
    user_id: int,
    start: datetime,
    end: datetime,
    session_id: Optional[str],
) -> dict[str, dict[str, dict]]:
    session_groups: dict[str, dict[str, dict]] = {}
    last_prompt_key_by_session: dict[str, str] = {}

    for obs in _iter_observations(client, user_id=user_id, start=start, end=end):
        obs_session_id = _extract_session_id(obs)
        if not obs_session_id:
            continue
        if session_id and obs_session_id != session_id:
            continue

        started_at = _extract_start_time(obs)
        prompt_text, prompt_truncated, prompt_created_at, prompt_key = _extract_last_user_prompt(
            obs,
            started_at=started_at,
        )
        if prompt_key:
            last_prompt_key_by_session[obs_session_id] = prompt_key
        else:
            prompt_key = last_prompt_key_by_session.get(obs_session_id)
        if not prompt_key:
            continue

        session_bucket = session_groups.setdefault(obs_session_id, {})
        prompt_bucket = session_bucket.get(prompt_key)
        if prompt_bucket is None:
            if not prompt_text:
                continue
            prompt_bucket = {
                "prompt": prompt_text,
                "prompt_truncated": prompt_truncated,
                "prompt_created_at": prompt_created_at,
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 0,
                "total_tokens": 0,
                "total_cost_usd": 0.0,
                "by_model": {},
                "last_seen": started_at,
            }
            session_bucket[prompt_key] = prompt_bucket

        if prompt_truncated:
            prompt_bucket["prompt_truncated"] = True

        if started_at and (prompt_bucket["last_seen"] is None or started_at > prompt_bucket["last_seen"]):
            prompt_bucket["last_seen"] = started_at

        input_tokens, output_tokens, cached_tokens, total_tokens = _extract_usage_tokens(obs)
        cost_usd = _extract_total_cost(obs)
        model_key = obs.model or obs.version or "unknown"

        prompt_bucket["input_tokens"] += input_tokens
        prompt_bucket["output_tokens"] += output_tokens
        prompt_bucket["cached_tokens"] += cached_tokens
        prompt_bucket["total_tokens"] += total_tokens
        prompt_bucket["total_cost_usd"] += cost_usd
        prompt_bucket["by_model"][model_key] = prompt_bucket["by_model"].get(model_key, 0.0) + cost_usd

    return session_groups


def _summarize_prompt_groups(prompt_groups: dict[str, dict]) -> dict[str, object]:
    summary = {
        "prompt_count": len(prompt_groups),
        "total_cost_usd": 0.0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cached_tokens": 0,
        "total_tokens": 0,
        "last_activity_at": None,
    }
    last_activity: Optional[datetime] = None
    for prompt in prompt_groups.values():
        summary["total_cost_usd"] += prompt["total_cost_usd"]
        summary["input_tokens"] += prompt["input_tokens"]
        summary["output_tokens"] += prompt["output_tokens"]
        summary["cached_tokens"] += prompt["cached_tokens"]
        summary["total_tokens"] += prompt["total_tokens"]
        prompt_last = prompt.get("last_seen") or prompt.get("prompt_created_at")
        if isinstance(prompt_last, datetime):
            if last_activity is None or prompt_last > last_activity:
                last_activity = prompt_last
    summary["last_activity_at"] = last_activity
    return summary



def _extract_last_user_prompt(
    observation,
    *,
    started_at: Optional[datetime],
    max_chars: int = 2000,
) -> tuple[Optional[str], bool, Optional[datetime], Optional[str]]:
    raw_prompt = getattr(observation, "input", None) or getattr(observation, "prompt", None)
    if raw_prompt is None:
        obs_data = observation.dict()
        raw_prompt = obs_data.get("input") or obs_data.get("prompt")

    if raw_prompt is None:
        return None, False, None, None

    messages = _extract_prompt_messages(raw_prompt)
    prompt_created_at = None
    prompt_text = None
    if messages:
        for item in reversed(messages):
            if isinstance(item, dict) and item.get("role") == "user" and item.get("content"):
                additional = item.get("additional_kwargs") or {}
                raw_created_at = additional.get("created_at") or item.get("created_at")
                prompt_created_at = _parse_datetime(raw_created_at)
                prompt_text = str(item.get("content"))
                break
    if prompt_text is None:
        prompt_text = _coerce_prompt_text(raw_prompt)

    prompt_truncated = False
    if len(prompt_text) > max_chars:
        prompt_text = prompt_text[:max_chars].rstrip() + "..."
        prompt_truncated = True

    if prompt_created_at:
        prompt_key = prompt_created_at.isoformat()
    elif started_at:
        prompt_key = started_at.isoformat()
    else:
        prompt_key = prompt_text

    return prompt_text, prompt_truncated, prompt_created_at, prompt_key


def _parse_datetime(value: Optional[object]) -> Optional[datetime]:
    if isinstance(value, datetime):
        return _normalize_datetime(value)
    if isinstance(value, str):
        try:
            normalized = value.replace("Z", "+00:00")
            return _normalize_datetime(datetime.fromisoformat(normalized))
        except ValueError:
            return None
    return None


async def build_prompt_level_csv(payload: LLMUsageRangeReportRequest) -> str:
    start = _normalize_datetime(payload.start_date)
    end = _normalize_datetime(payload.end_date)
    if end <= start: raise ValueError("end_date must be after start_date")

    client = get_client()
    user_cache: dict[UUID, dict] = {}

    async def get_user_info(user_id: UUID):
        if user_id in user_cache: return user_cache[user_id]
        user = await db_service.get_user(user_id)
        if user:
            user_cache[user_id] = {
                "email": user.email,
                "name": f"{user.first_name or ''} {user.last_name or ''}".strip(),
            }
        else:
            user_cache[user_id] = {"email": None, "name": None}
        return user_cache[user_id]

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".csv")
    file_path = tmp.name
    tmp.close()

    with open(file_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow([
            "user_id", "user_email", "user_name", "session_id", "started_at", "end_time",
            "model", "prompt", "input_tokens", "input_cached_tokens", "input_uncached_tokens",
            "output_tokens", "cached_cost", "uncached_cost", "output_cost", "total_cost_usd",
        ])

        limit = 100
        page = 1
        while True:
            observations = client.api.observations.get_many(
                type="GENERATION", from_start_time=start, to_start_time=end, limit=limit, page=page,
            )

            for obs in observations.data:
                user_id = _extract_user_id(obs, None)
                user_email, user_name = None, None
                if isinstance(user_id, UUID):
                    user_info = await get_user_info(user_id)
                    user_email = user_info["email"]
                    user_name = user_info["name"]

                session_id = _extract_session_id(obs)
                started_at = _extract_start_time(obs)
                end_time = _extract_end_time(obs)
                model_key = _extract_model(obs)

                input_total, output_tokens, input_cached, total_tokens = _extract_usage_tokens(obs)
                total_cost = _extract_total_cost(obs)
                input_uncached = input_total - input_cached

                if total_tokens > 0:
                    cached_cost = total_cost * input_cached / total_tokens
                    uncached_cost = total_cost * input_uncached / total_tokens
                    output_cost = total_cost * output_tokens / total_tokens
                else:
                    cached_cost = uncached_cost = output_cost = 0.0

                prompt_text, _, _, _ = _extract_last_user_prompt(obs, started_at=started_at)

                writer.writerow([
                    str(user_id) if user_id else None, user_email, user_name, session_id,
                    started_at.isoformat() if started_at else None,
                    end_time.isoformat() if end_time else None, 
                    model_key, prompt_text, input_total, input_cached, input_uncached,
                    output_tokens, cached_cost, uncached_cost, output_cost, total_cost,
                ])

            if len(observations.data) < limit: break
            page += 1

    return file_path

async def build_hierarchical_usage_report(payload: LLMUsageRangeReportRequest):
    start = _normalize_datetime(payload.start_date)
    end = _normalize_datetime(payload.end_date)

    if end <= start:
        raise ValueError("end_date must be after start_date")

    client = get_client()

    # correct async call
    user_map = await db_service.get_all_users_map()
    user_map = {str(k): v for k, v in user_map.items()}

    result = {}

    page = 1
    limit = 100
    MAX_PAGES = 10

    # global dedup set (for gpt-4o-mini issue)
    seen_observations = set()

    while page <= MAX_PAGES:
        logger.info(f"[Hierarchy] Fetching page {page}")

        observations = client.api.observations.get_many(
            type="GENERATION",
            from_start_time=start,
            to_start_time=end,
            limit=limit,
            page=page,
        )

        for obs in observations.data:
            user_id = _extract_user_id(obs, None)
            session_id = _extract_session_id(obs)
            model = _extract_model(obs)
            started_at = _extract_start_time(obs)

            if not user_id or not session_id:
                continue
            
            # normalize user_id
            user_id_str = str(user_id)

            # FILTER: only users present in DB
            if user_id_str not in user_map:
                continue

            input_tokens, output_tokens, cached_tokens, total_tokens = _extract_usage_tokens(obs)
            cost = _extract_total_cost(obs)

            prompt, truncated, _, prompt_key = _extract_last_user_prompt(
                obs, started_at=started_at
            )

            # =========================================================
            #  DEDUP FIX (ONLY FOR gpt-4o-mini)
            # =========================================================
            if model and model.startswith("gpt-4o-mini"):

                dedup_key = (
                   session_id,
                   (prompt or "").strip(),
                    total_tokens,
                    output_tokens,
                   )

                if dedup_key in seen_observations:
                    continue

                seen_observations.add(dedup_key)

            # =========================================================
            # USER INFO
            # =========================================================
            user_info = user_map.get(user_id_str, {})

            # ---------------- USER LEVEL ----------------
            user_bucket = result.setdefault(user_id, {
                "user_id": str(user_id),
                "user_email": user_info.get("email"),
                "user_name": user_info.get("name"),

                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 0,
                "total_tokens": 0,
                "total_cost_usd": 0,

                "sessions": {}
            })

            # aggregate user
            user_bucket["input_tokens"] += input_tokens
            user_bucket["output_tokens"] += output_tokens
            user_bucket["cached_tokens"] += cached_tokens
            user_bucket["total_tokens"] += total_tokens
            user_bucket["total_cost_usd"] += cost

            # ---------------- SESSION LEVEL ----------------
            session_bucket = user_bucket["sessions"].setdefault(session_id, {
                "session_id": session_id,
                "session_start": started_at,

                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 0,
                "total_tokens": 0,
                "total_cost_usd": 0,

                "models": {}
            })

            session_bucket["input_tokens"] += input_tokens
            session_bucket["output_tokens"] += output_tokens
            session_bucket["cached_tokens"] += cached_tokens
            session_bucket["total_tokens"] += total_tokens
            session_bucket["total_cost_usd"] += cost

            # ---------------- MODEL LEVEL ----------------
            model_bucket = session_bucket["models"].setdefault(model, {
                "model": model,

                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 0,
                "total_tokens": 0,
                "total_cost_usd": 0,

                "prompts": [],
                "seen_prompts": set()
            })

            model_bucket["input_tokens"] += input_tokens
            model_bucket["output_tokens"] += output_tokens
            model_bucket["cached_tokens"] += cached_tokens
            model_bucket["total_tokens"] += total_tokens
            model_bucket["total_cost_usd"] += cost

            # ---------------- PROMPT LEVEL ----------------
            if prompt_key not in model_bucket["seen_prompts"]:
                model_bucket["seen_prompts"].add(prompt_key)

                model_bucket["prompts"].append({
                    "prompt": prompt,
                    "prompt_truncated": truncated,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cached_tokens": cached_tokens,
                    "total_tokens": total_tokens,
                    "cost_usd": cost,
                })

        if len(observations.data) < limit:
            break

        page += 1

    # =========================================================
    # CLEAN RESPONSE
    # =========================================================
    final = []

    for user in result.values():
        sessions = []

        for session in user["sessions"].values():
            models = []

            for model in session["models"].values():
                model.pop("seen_prompts", None)
                models.append(model)

            session["models"] = models
            sessions.append(session)

        user["sessions"] = sessions
        final.append(user)

    # =========================================================
    # COMPANY TOTALS
    # =========================================================
    company_totals = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cached_tokens": 0,
        "total_tokens": 0,
        "total_cost_usd": 0,
    }

    for user in final:
        company_totals["input_tokens"] += user["input_tokens"]
        company_totals["output_tokens"] += user["output_tokens"]
        company_totals["cached_tokens"] += user["cached_tokens"]
        company_totals["total_tokens"] += user["total_tokens"]
        company_totals["total_cost_usd"] += user["total_cost_usd"]

    return {
        "items": final,
        "company_totals": company_totals,
        "start_date": start,
        "end_date": end,
    }