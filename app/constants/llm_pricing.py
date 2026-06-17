"""
Central pricing config for LLMs (USD per 1K tokens)

Formula:
Total cost =
  (uncached_input_tokens × input_price)
+ (cached_input_tokens × cached_input_price)
+ (output_tokens × output_price)
"""

from typing import Dict

# ----------------------------------------
# Pricing table (USD per 1K tokens)
# ----------------------------------------


LLM_PRICING: Dict[str, Dict[str, float]] = {
    # GPT-5.4 family (2026 Flagship)
    "gpt-5.4": {
        "input": 2.50, "cached_input": 0.25, "output": 15.00
    },
    "gpt-5.4-mini": {
        "input": 0.75, "cached_input": 0.075, "output": 4.50
    },

    # GPT-5.2 family (Efficiency Tier)
    "gpt-5.2": {
        "input": 1.75, "cached_input": 0.175, "output": 14.00
    },
    "gpt-5.2-mini": {
        "input": 0.25, "cached_input": 0.025, "output": 2.00
    },

    # GPT-4.1 family (High Context 1M+)
    "gpt-4.1": {
        "input": 2.00, "cached_input": 0.50, "output": 8.00
    },
    "gpt-4.1-mini": {
        "input": 0.40, "cached_input": 0.10, "output": 1.60
    },

    # GPT-4o family (Legacy Stable)
    "gpt-4o": {
        "input": 2.50, "cached_input": 1.25, "output": 10.00
    },
    "gpt-4o-mini": {
        "input": 0.15, "cached_input": 0.075, "output": 0.60
    },
    "gpt-4o-mini-2024-07-18": {
        "input": 0.15, "cached_input": 0.015, "output": 0.60
    },
}

# ----------------------------------------
# Resolve pricing
# ----------------------------------------

def resolve_model_pricing(model: str) -> Dict[str, float] | None:
    """
    Resolve pricing using:
    1. Exact match
    2. Family fallback (strip version)
    """

    if not model:
        return None

    # Remove provider prefix (openai:gpt-4o → gpt-4o)
    if ":" in model:
        model = model.split(":")[-1]
    # 1. Exact match
    if model in LLM_PRICING:
        return LLM_PRICING[model]

    # 2. Strip version suffix (gpt-4o-mini-2024-07-18 → gpt-4o-mini)
    parts = model.split("-")
    for i in range(len(parts), 0, -1):
        candidate = "-".join(parts[:i])
        if candidate in LLM_PRICING:
            return LLM_PRICING[candidate]

    return None


# ----------------------------------------
# Cost calculation
# ----------------------------------------

def calculate_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int,
) -> float:
    """
    Returns cost in USD
    """

    pricing = resolve_model_pricing(model)
    if not pricing:
        return 0.0

    uncached_input = max(0, input_tokens - cached_tokens)

    cost = (
        (uncached_input / 1_000_000) * pricing["input"]
        + (cached_tokens / 1_000_000) * pricing["cached_input"]
        + (output_tokens / 1_000_000) * pricing["output"]
    )

    return round(cost, 8)