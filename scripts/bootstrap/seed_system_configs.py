#!/usr/bin/env python3
import asyncio
import sys
import os

# Add project root to path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.config import settings
from app.core.rate_limits import RATE_LIMIT_AUTH_DEFAULT, RATE_LIMIT_CHAT_DEFAULT, RATE_LIMIT_DEFAULT
from app.services.database import database_service
from app.models.system_config import SystemConfig
from sqlalchemy import select

CONFIGS_TO_SEED = [
    # Quotas
    {"key": "quota.storage_gb", "value": 50, "category": "quota", "description": "Max storage allowed per user in GB"},
    {
        "key": "quota.max_file_upload_size",
        "value": 5,
        "category": "quota",
        "description": "Max file size allowed for upload per file in GB",
    },
    {
        "key": "quota.max_input_chars",
        "value": 16000,
        "category": "quota",
        "description": "Max characters allowed per user chat prompt",
    },
    {
        "key": "quota.max_agent_iterations",
        "value": 35,
        "category": "quota",
        "description": "Max thinking/tool-call loops the agent can perform per request",
    },
    # Rate Limits
    {
        "key": "rate_limit.auth",
        "value": [RATE_LIMIT_AUTH_DEFAULT],
        "category": "rate_limits",
        "description": "Rate limit for authentication and account-recovery endpoints",
    },
    {
        "key": "rate_limit.chat",
        "value": [RATE_LIMIT_CHAT_DEFAULT],
        "category": "rate_limits",
        "description": "Rate limit for AI agent chat endpoint",
    },
    {
        "key": "rate_limit.default",
        "value": [RATE_LIMIT_DEFAULT],
        "category": "rate_limits",
        "description": "Default global rate limit for most endpoints",
    },
    # AI & LLM Settings
    {
        "key": "ai.max_context_messages",
        "value": 30,
        "category": "ai",
        "description": "Max number of messages to keep in agent context window (truncation limit)",
    },
    # Billing & Pricing
    {
        "key": "billing.pricing_rates",
        "value": {
            "MAPBOX_TILE": 0.00025,
            "VECTOR_TILE": 0.00010,
            "RASTER_TILE": 0.00050,
            "VECTOR_TILE_GATEWAY": 0.0001,
            "RASTER_TILE_GATEWAY": 1,
            "NETWORK_EGRESS_MB": 0.00001,
            "GCS_STORAGE_GB_MONTH": 0.366836,
        },
        "category": "billing",
        "description": "Canonical unit rates for infrastructure and API consumption (USD).",
    },
    {
        "key": "billing.infra_components",
        "value": {
            "VM": 45.00,
            "CLOUDSQL": 198.946,
            "REDIS": 35.77,
            "CLOUD_RUN_API": 39.42,
            "CLOUD_RUN_WEB": 13.14,
            "CLOUD_RUN_FLOWER": 13.14,
            "WORKER_POOL_LIGHT": 131.17925,
            "WORKER_POOL_HEAVY": 72.08079,
            "WORKER_POOL_BEAT": 32.794812,
            "artifact_registry_repository":5.522177,


        },
        "category": "billing",
        "description": "Estimated monthly fixed and shared platform service costs (USD).",
    },
]


async def seed_system_configs():
    print(f"🚀 Seeding {len(CONFIGS_TO_SEED)} system configurations...")

    async with database_service.get_session_maker() as session:
        seed_keys = {cfg["key"] for cfg in CONFIGS_TO_SEED}

        # Warn about configs in DB not covered by seed — do NOT delete them,
        # they may be admin-created keys managed outside of code.
        existing_rows = (await session.execute(select(SystemConfig))).scalars().all()
        for existing in existing_rows:
            if existing.key not in seed_keys:
                print(f"ℹ️  Skipping unknown System Config (admin-managed): {existing.key}")

        for cfg in CONFIGS_TO_SEED:
            stmt = select(SystemConfig).where(SystemConfig.key == cfg["key"])
            res = await session.execute(stmt)
            existing = res.scalars().first()

            if existing:
                # Dict configs: seed fills in any new keys; admin-set values take precedence
                if isinstance(existing.value, dict) and isinstance(cfg["value"], dict):
                    merged = {**cfg["value"], **existing.value}
                    if merged != existing.value:
                        print(f"🔄 Merging missing config keys: {cfg['key']}")
                        existing.value = merged
                        session.add(existing)
                # Scalar configs: only sync metadata, never overwrite admin-set values
                elif existing.description != cfg["description"] or existing.category != cfg["category"]:
                    print(f"🔄 Updating System Config Metadata: {cfg['key']}")
                    existing.description = cfg["description"]
                    existing.category = cfg["category"]
                    session.add(existing)
            else:
                print(f"✨ Creating System Config: {cfg['key']}")
                session.add(SystemConfig(**cfg))

        await session.commit()
    print("✅ System configurations seeded.")


if __name__ == "__main__":
    asyncio.run(seed_system_configs())
