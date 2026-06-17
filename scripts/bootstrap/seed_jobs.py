#!/usr/bin/env python3
import asyncio
import sys
import os

# Add project root to path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import select
from app.services.database import database_service
from app.models.job import Job

# Centralized GCP Pricing Rates (Benchmark: us-east1)
# These are used for seeding initial job tier costs.
GCP_VCPU_RATE = 0.00001800
GCP_MEM_GB_RATE = 0.00000200
GCP_SSD_GB_RATE = 0.0000000304

JOBS_TO_SEED = [
    # --- Cloud Run MVP tiers ---
    {
        "name": "cloudrun_xs",
        "executor": "cloud_run",
        "identifier": "griidai-job-cloudrun-xs",
        "cpu": 1.0,
        "memory_mib": 2048,
        "cpu_price_per_sec": GCP_VCPU_RATE,
        "memory_price_per_sec": GCP_MEM_GB_RATE,
        "config": {"region": "us-east1"},
    },
    {
        "name": "cloudrun_s",
        "executor": "cloud_run",
        "identifier": "griidai-job-cloudrun-s",
        "cpu": 2.0,
        "memory_mib": 4096,
        "cpu_price_per_sec": GCP_VCPU_RATE,
        "memory_price_per_sec": GCP_MEM_GB_RATE,
        "config": {"region": "us-east1"},
    },
    {
        "name": "cloudrun_m",
        "executor": "cloud_run",
        "identifier": "griidai-job-cloudrun-m",
        "cpu": 4.0,
        "memory_mib": 8192,
        "cpu_price_per_sec": GCP_VCPU_RATE,
        "memory_price_per_sec": GCP_MEM_GB_RATE,
        "config": {"region": "us-east1"},
    },
    {
        "name": "cloudrun_l",
        "executor": "cloud_run",
        "identifier": "griidai-job-cloudrun-l",
        "cpu": 4.0,
        "memory_mib": 16384,
        "cpu_price_per_sec": GCP_VCPU_RATE,
        "memory_price_per_sec": GCP_MEM_GB_RATE,
        "config": {"region": "us-east1"},
    },
    {
        "name": "cloudrun_xl",
        "executor": "cloud_run",
        "identifier": "griidai-job-cloudrun-xl",
        "cpu": 6.0,
        "memory_mib": 24576,
        "cpu_price_per_sec": GCP_VCPU_RATE,
        "memory_price_per_sec": GCP_MEM_GB_RATE,
        "config": {"region": "us-east1"},
    },
    {
        "name": "cloudrun_xxl",
        "executor": "cloud_run",
        "identifier": "griidai-job-cloudrun-xxl",
        "cpu": 8.0,
        "memory_mib": 32768,
        "cpu_price_per_sec": GCP_VCPU_RATE,
        "memory_price_per_sec": GCP_MEM_GB_RATE,
        "config": {"region": "us-east1"},
    },
    # --- Batch MVP tiers (hard cap: 64 GB) ---
    {
        "name": "batch_s",
        "executor": "batch",
        "identifier": "n2-standard-4",
        "cpu": 4.0,
        "memory_mib": 16384,
        "cpu_price_per_sec": GCP_VCPU_RATE * 1.5,
        "memory_price_per_sec": GCP_MEM_GB_RATE * 1.5,
        "ssd_count": 0,
        "config": {"region": "us-east1", "provisioning_model": "STANDARD"},
    },
    {
        "name": "batch_m",
        "executor": "batch",
        "identifier": "n2-standard-8",
        "cpu": 8.0,
        "memory_mib": 32768,
        "cpu_price_per_sec": GCP_VCPU_RATE * 1.5,
        "memory_price_per_sec": GCP_MEM_GB_RATE * 1.5,
        "ssd_count": 0,
        "config": {"region": "us-east1", "provisioning_model": "STANDARD"},
    },
    {
        "name": "batch_l",
        "executor": "batch",
        "identifier": "n2-standard-16",
        "cpu": 16.0,
        "memory_mib": 65536,
        "cpu_price_per_sec": GCP_VCPU_RATE * 1.5,
        "memory_price_per_sec": GCP_MEM_GB_RATE * 1.5,
        "ssd_count": 0,
        "config": {"region": "us-east1", "provisioning_model": "STANDARD"},
    },
]


async def seed_jobs():
    print(f"🚀 Seeding {len(JOBS_TO_SEED)} job templates...")
    async with database_service.get_session_maker() as session:
        # 1. Declarative Deactivation: Identify jobs no longer in the list
        current_names = [cfg["name"] for cfg in JOBS_TO_SEED]

        # We deactivate jobs instead of deleting to preserve historical task links
        deactivate_stmt = select(Job).where(Job.executor.in_(["cloud_run", "batch"]), Job.name.not_in(current_names))
        res = await session.execute(deactivate_stmt)
        orphans = res.scalars().all()
        if orphans:
            print(f"🧹 Deactivating {len(orphans)} legacy jobs...")
            for orphan in orphans:
                orphan.is_active = False
                session.add(orphan)

        # 2. Upsert Current Jobs
        for cfg in JOBS_TO_SEED:
            stmt = select(Job).where(Job.name == cfg["name"], Job.executor == cfg["executor"])
            res = await session.execute(stmt)
            all_existing = res.scalars().all()

            # Dedup: delete extra rows, keep one
            if len(all_existing) > 1:
                print(f"⚠️  Dedup: Found {len(all_existing)} duplicate rows for '{cfg['name']}', removing extras...")
                for dup in all_existing[1:]:
                    await session.delete(dup)
            existing = all_existing[0] if all_existing else None

            # Ensure current jobs are active
            job_data = {**cfg, "is_active": True}

            if existing:
                print(f"🔄 Updating Job Template: {cfg['name']} ({cfg['executor']})")
                for k, v in job_data.items():
                    setattr(existing, k, v)
                session.add(existing)
            else:
                print(f"✨ Creating Job Template: {cfg['name']} ({cfg['executor']})")
                session.add(Job(**job_data))

        await session.commit()
    print("✅ Job templates seeded.")


if __name__ == "__main__":
    asyncio.run(seed_jobs())
