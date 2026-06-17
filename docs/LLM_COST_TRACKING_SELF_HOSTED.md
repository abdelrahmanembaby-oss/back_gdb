# Self-Hosted LLM Cost Tracking — Migration Plan

Replace Langfuse (used only for cost reporting) with our own Postgres-backed system.
Langfuse stays active in dev/staging for trace debugging; removed from production only.

---

## Why

- We only use Langfuse for one thing: cost numbers in the admin report table.
- The data already flows through our own code (`DynamicModelMiddleware`). We ship it to Langfuse and then pay to fetch it back via paginated HTTP calls.
- Direct Postgres query will be faster and never rate-limited.
- Full control over schema — can add `routing_category`, `tool_name`, etc. whenever needed.

---

## What We Are NOT Losing (yet)

- Evals, trace visualization, prompt versioning — none of these are in use today.
- When those become priorities, revisit: either re-enable Langfuse in prod, or adopt a self-hostable alternative (Arize Phoenix, Langfuse self-hosted).

---

## Files Involved

### Backend — New Files
| File | Purpose |
|------|---------|
| `app/models/llm_usage.py` | SQLModel table: `llm_usage_logs` |
| `app/constants/llm_pricing.py` | Static dict of per-token prices per model |
| `app/services/llm_usage_service.py` | All query/aggregation logic (replaces `langfuse_usage.py`) |
| `alembic/versions/xxxx_add_llm_usage_logs.py` | DB migration |

### Backend — Modified Files
| File | What Changes |
|------|-------------|
| `app/core/agents/graph.py` | `DynamicModelMiddleware.awrap_model_call` — extract `usage_metadata` from AIMessage response, fire-and-forget write to DB. Also remove `get_langfuse_handler()` call from `_build_run_config` when prod flag is off. |
| `app/utils/langfuse_usage.py` | Keep file, wrap all functions behind `LANGFUSE_ENABLED` env flag so it still works in dev/staging. |
| `app/api/v1/admin/reports.py` | Swap `langfuse_usage` imports for `llm_usage_service` imports. API surface stays identical — same endpoint URLs, same request/response schemas. |
| `app/schemas/dev.py` | No changes needed — reuse existing `LLMUsage*` schemas as-is. |
| `app/core/config.py` | Add `LLM_USAGE_ENABLED = True` flag. Keep existing `LANGFUSE_*` env vars (used in dev). |

### Frontend — No Changes
The API endpoints keep the same URLs and response shapes. Frontend (`UserUsageReport.tsx`, `CostReport.tsx`) does not need to change.

---

## Phase 1 — DB Schema

### New table: `llm_usage_logs`

```python
# app/models/llm_usage.py
class LLMUsageLog(SQLModel, table=True):
    __tablename__ = "llm_usage_logs"

    id: int = Field(default=None, primary_key=True)
    user_id: int = Field(index=True)
    session_id: str = Field(index=True)          # UUID string (thread_id)
    model: str                                    # e.g. "openai:gpt-4.1"
    provider: str                                 # openai | anthropic | google
    routing_category: str | None = None           # CHAT | EXECUTION | ANALYSIS | etc.
    input_tokens: int = Field(default=0)
    output_tokens: int = Field(default=0)
    cached_tokens: int = Field(default=0)
    total_tokens: int = Field(default=0)
    cost_usd: float = Field(default=0.0)
    prompt_preview: str | None = None             # first 500 chars of last human message
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc), index=True)
```

**Indexes needed:**
- `(user_id, created_at)` — user-range queries
- `(session_id, created_at)` — session drill-down
- `(created_at)` — company-wide range queries

---

## Phase 2 — Model Pricing Config

```python
# app/constants/llm_pricing.py
# Prices in USD per 1M tokens. Update when models are added/repriced.

LLM_PRICING: dict[str, dict] = {
    # OpenAI
    "gpt-4.1":            {"input": 2.00,  "cached_input": 0.50,  "output": 8.00},
    "gpt-4.1-mini":       {"input": 0.40,  "cached_input": 0.10,  "output": 1.60},
    "gpt-4o":             {"input": 2.50,  "cached_input": 1.25,  "output": 10.00},
    "gpt-4o-mini":        {"input": 0.15,  "cached_input": 0.075, "output": 0.60},
    # Anthropic
    "claude-opus-4":      {"input": 15.00, "cached_input": 1.50,  "output": 75.00},
    "claude-sonnet-4":    {"input": 3.00,  "cached_input": 0.30,  "output": 15.00},
    "claude-haiku-4":     {"input": 0.80,  "cached_input": 0.08,  "output": 4.00},
    # Google
    "gemini-2.0-flash":   {"input": 0.10,  "cached_input": 0.025, "output": 0.40},
    "gemini-2.5-pro":     {"input": 1.25,  "cached_input": 0.31,  "output": 10.00},
}

def calculate_cost(model: str, input_tokens: int, cached_tokens: int, output_tokens: int) -> float:
    """Calculate cost in USD. Falls back to 0 for unknown models."""
    # Normalize model string — strip provider prefix (e.g. "openai:gpt-4.1" → "gpt-4.1")
    model_key = model.split(":")[-1].lower()
    
    # Try exact match, then prefix match
    pricing = LLM_PRICING.get(model_key)
    if not pricing:
        for key in LLM_PRICING:
            if model_key.startswith(key):
                pricing = LLM_PRICING[key]
                break
    if not pricing:
        return 0.0

    uncached_input = max(0, input_tokens - cached_tokens)
    cost = (
        (uncached_input * pricing["input"])
        + (cached_tokens * pricing["cached_input"])
        + (output_tokens * pricing["output"])
    ) / 1_000_000
    return round(cost, 8)
```

**Important:** Every time a new model is added to the router / LLM factory, add its pricing here too. Zero-cost entries are fine — at least the token counts will be captured.

---

## Phase 3 — Middleware Tap

In `app/core/agents/graph.py`, inside `DynamicModelMiddleware.awrap_model_call`, after the model call completes and before returning:

```python
# After: stamped_result is built
# Add this block — fire and forget, never blocks the response

async def _persist_usage(messages, state, selected_model):
    from app.services.llm_usage_service import write_usage_log
    for message in messages:
        if not isinstance(message, AIMessage):
            continue
        usage = getattr(message, "usage_metadata", None)
        if not usage:
            continue
        await write_usage_log(
            user_id=state.get("user_id"),
            session_id=state.get("session_id"),
            model=selected_model,
            routing_category=state.get("routing_category"),
            input_tokens=usage.get("input_tokens", 0),
            output_tokens=usage.get("output_tokens", 0),
            cached_tokens=usage.get("input_token_details", {}).get("cache_read", 0),
            messages=state.get("messages", []),
        )

asyncio.create_task(_persist_usage(stamped_result, state, selected_model))
```

**Note:** `usage_metadata` is the standard LangChain field on `AIMessage`. It is populated by all major providers (OpenAI, Anthropic, Google). The `input_token_details.cache_read` field is where cached tokens live in LangChain's unified schema.

---

## Phase 4 — Usage Service (replaces langfuse_usage.py)

```
app/services/llm_usage_service.py
```

Functions to implement — **same signatures as current langfuse_usage.py exports**:

| Function | What it does |
|----------|-------------|
| `write_usage_log(...)` | Insert one row into `llm_usage_logs` |
| `build_range_report(payload)` | Aggregate by user → model → day → session. Returns `LLMUsageRangeReportResponse` |
| `build_session_summaries(payload)` | List sessions for a user with cost/token totals. Returns `LLMUsageSessionListResponse` |
| `build_session_prompts(payload)` | Prompt-level breakdown for one session. Returns `LLMUsageSessionPromptsResponse` |
| `build_hierarchical_usage_report(payload)` | Full user→session→model→prompt tree. Returns same dict shape as current Langfuse version |
| `build_prompt_level_csv(payload)` | CSV export of all observations in range |

All of these become simple SQLAlchemy queries with `GROUP BY` instead of paginated Langfuse API calls.

---

## Phase 5 — API Layer Update

`app/api/v1/admin/reports.py` changes:

```python
# Before
from app.utils.langfuse_usage import (
    build_prompt_level_csv,
    build_range_langfuse_report,
    build_session_prompts,
    build_session_summaries,
    build_hierarchical_usage_report,
)

# After
from app.services.llm_usage_service import (
    build_prompt_level_csv,
    build_range_report as build_range_langfuse_report,
    build_session_prompts,
    build_session_summaries,
    build_hierarchical_usage_report,
)
```

Also: remove the `to_thread.run_sync` wrappers — new service functions will be proper `async def`.

---

## Phase 6 — Langfuse Gating

In `app/utils/langfuse_usage.py`, wrap `get_langfuse_handler()`:

```python
def get_langfuse_handler() -> Optional[LangfuseCallbackHandler]:
    if not settings.LANGFUSE_ENABLED:          # new flag, default False in prod
        return None
    if not settings.LANGFUSE_PUBLIC_KEY or not settings.LANGFUSE_SECRET_KEY:
        return None
    ...
```

In `.env.production`: `LANGFUSE_ENABLED=false`
In `.env.development` / `.env.staging`: `LANGFUSE_ENABLED=true`

This keeps full Langfuse tracing in dev/staging with zero code deletion.

---

## Migration / Rollout Order

```
1. Add llm_pricing.py                          (no deps)
2. Add llm_usage.py model + Alembic migration  (no deps)
3. Add write_usage_log() to service            (deps: 1, 2)
4. Tap DynamicModelMiddleware                  (deps: 3) ← data starts flowing
5. Build query functions in service            (deps: 2)
6. Swap imports in reports.py                  (deps: 5)
7. Gate Langfuse via LANGFUSE_ENABLED flag     (deps: 6)
8. Verify admin report shows correct data      (manual QA)
9. Set LANGFUSE_ENABLED=false in prod          (deps: 8)
```

Steps 1–4 can be deployed independently and safely (write-only, no reads yet, existing Langfuse still works). Step 6 is the cutover.

---

## Data Gap on Cutover

There will be a gap — historical data in Langfuse won't be in the new table. Options:
- **Accept the gap** — report from cutover date forward. Tell boss: "data before X is in Langfuse, after X is in our system." Simplest.
- **Backfill** — one-time script that reads Langfuse API and inserts into `llm_usage_logs`. Worth doing if boss needs historical continuity. Probably 1 extra day.

Recommendation: accept the gap unless specifically asked for backfill.

---

## Ongoing Maintenance

- **When adding a new model**: add its pricing to `llm_pricing.py`. If pricing is unknown, add with zero values (tokens still tracked).
- **When providers change pricing**: update `llm_pricing.py`. Old rows are unaffected (cost is calculated at write time and stored).
- **No Langfuse renewal needed** once `LANGFUSE_ENABLED=false` in prod.

---

## Effort Estimate

| Phase | Est. Time |
|-------|-----------|
| DB model + migration | 0.5d |
| Pricing config | 0.5d |
| Middleware tap + write_usage_log | 1d |
| Query service (all 5 functions) | 1d |
| API swap + test | 0.5d |
| Langfuse gating + QA | 0.5d |
| **Total** | **~4 days** |
