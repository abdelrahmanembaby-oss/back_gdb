#!/usr/bin/env python3
"""Seed the DependencyRegistry with Packages, APIs, and System Tools."""

import asyncio
import sys
import os
import re
from pathlib import Path

# Add project root to path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services.database import database_service
from app.models.dependency import DependencyRegistry, DependencyStatus, DependencyCategory
from app.constants.dependency_metadata import DEPENDENCY_URLS
from sqlalchemy import select, delete

# ==============================================================================
# 1. CORE SYSTEM TOOLS (NATIVE)
# ==============================================================================
SYSTEM_TOOLS = [
    {"name": "gdal", "license": "MIT/X", "citation": "GDAL/OGR contributors"},
    {"name": "tippecanoe", "license": "BSD-2-Clause", "citation": "Felt / Mapbox"},
    {"name": "duckdb", "license": "MIT", "citation": "DuckDB Labs"},
    {"name": "pmtiles", "license": "BSD-3-Clause", "citation": "Protomaps"},
    {"name": "python", "license": "PSFL", "citation": "Python Software Foundation"},
    {"name": "osmium", "license": "GPL-3.0", "citation": "Osmium contributors"},
]

# ==============================================================================
# 2. ESSENTIAL PLATFORM APIS
# ==============================================================================
PLATFORM_APIS = [
    {"name": "openai", "license": "Proprietary", "citation": "OpenAI LP"},
    {"name": "google-cloud-storage", "license": "Apache-2.0", "citation": "Google Cloud"},
    {"name": "google-cloud-batch", "license": "Apache-2.0", "citation": "Google Cloud"},
    {"name": "tavily", "license": "Proprietary", "citation": "Tavily AI"},
    {"name": "mapbox", "license": "Proprietary", "citation": "Mapbox Inc."},
    {"name": "langfuse", "license": "MIT / Proprietary", "citation": "Langfuse GmbH"},
]

# ==============================================================================
# 3. FRONTEND ASSETS (STATIC)
# ==============================================================================
FRONTEND_ASSETS = [
    {"name": "@heroui/react", "license": "MIT", "citation": "HeroUI"},
    {"name": "@monaco-editor/react", "license": "MIT", "citation": "Suren-Atheary"},
    {"name": "@reduxjs/toolkit", "license": "MIT", "citation": "Redux Team"},
    {"name": "@tailwindcss/vite", "license": "MIT", "citation": "Tailwind Labs"},
    {"name": "@tanstack/react-query", "license": "MIT", "citation": "TanStack"},
    {"name": "@tanstack/react-table", "license": "MIT", "citation": "TanStack"},
    {"name": "@tanstack/react-virtual", "license": "MIT", "citation": "TanStack"},
    {"name": "@vis.gl/react-maplibre", "license": "MIT", "citation": "vis.gl"},
    {"name": "axios", "license": "MIT", "citation": "Axios Team"},
    {"name": "framer-motion", "license": "MIT", "citation": "Framer"},
    {"name": "idb", "license": "Apache-2.0", "citation": "Jake Archibald"},
    {"name": "maplibre-gl", "license": "BSD-3-Clause", "citation": "MapLibre Contributors"},
    {"name": "maplibregl-mapbox-request-transformer", "license": "MIT", "citation": "Wykobi"},
    {"name": "pmtiles", "license": "BSD-3-Clause", "citation": "Protomaps"},
    {"name": "react", "license": "MIT", "citation": "Meta Open Source"},
    {"name": "react-dom", "license": "MIT", "citation": "Meta Open Source"},
    {"name": "react-icons", "license": "MIT", "citation": "React Icons"},
    {"name": "react-markdown", "license": "MIT", "citation": "Remark"},
    {"name": "react-redux", "license": "MIT", "citation": "Redux Team"},
    {"name": "react-resizable-panels", "license": "MIT", "citation": "Brian Vaughn"},
    {"name": "react-router-dom", "license": "MIT", "citation": "Remix Software"},
    {"name": "react-syntax-highlighter", "license": "MIT", "citation": "Conorocha"},
    {"name": "recharts", "license": "MIT", "citation": "Recharts Group"},
    {"name": "redux-persist", "license": "MIT", "citation": "Redux Team"},
    {"name": "rehype-raw", "license": "MIT", "citation": "Rehype"},
    {"name": "remark-gfm", "license": "MIT", "citation": "Remark"},
    {"name": "tailwindcss", "license": "MIT", "citation": "Tailwind Labs"},
    {"name": "uuid", "license": "MIT", "citation": "UUID Team"},
    {"name": "vite", "license": "MIT", "citation": "Vite Team"},
    {"name": "typescript", "license": "Apache-2.0", "citation": "Microsoft"},
    {"name": "eslint", "license": "MIT", "citation": "ESLint Team"},
]

def extract_deps_from_file(file_path: Path) -> list[str]:
    """Robust line-by-line parser to extract package names from a toml file."""
    if not file_path.exists():
        print(f"Warning: {file_path} not found, skipping...")
        return []

    lines = file_path.read_text().splitlines()
    packages = []
    in_deps_block = False

    for line in lines:
        clean_line = line.strip()

        # Start of dependencies block
        if clean_line.startswith("dependencies = ["):
            in_deps_block = True
            continue

        # End of dependencies block
        if in_deps_block and (clean_line == "]" or clean_line.startswith("[")):
            in_deps_block = False
            break

        if in_deps_block:
            if not clean_line or clean_line.startswith("#"):
                continue

            # Extract the package name part before any version specifier or semicolon
            name_match = re.search(r"[\"']([\w\-\[\]\.]+)", clean_line)
            if name_match:
                packages.append(name_match.group(1))

    return packages

async def seed_dependencies():
    root = Path(__file__).parent.parent.parent

    # --- 1. PREPARE PACKAGES ---
    base_deps = extract_deps_from_file(root / "pyproject.toml")
    cloud_deps = extract_deps_from_file(root / "pyproject.cloudrun.toml")
    all_packages = sorted(list(set(base_deps + cloud_deps)))

    current_system_tool_names = [t["name"] for t in SYSTEM_TOOLS]
    current_api_names = [a["name"] for a in PLATFORM_APIS]
    current_asset_names = [a["name"] for a in FRONTEND_ASSETS]

    print(f"🚀 Seeding {len(all_packages)} Python packages...")

    async with database_service.get_session_maker() as session:
        # Cleanup old native packages no longer in pyproject.toml
        await session.execute(delete(DependencyRegistry).where(
            DependencyRegistry.status == DependencyStatus.NATIVE.value,
            DependencyRegistry.category == DependencyCategory.PACKAGE.value,
            DependencyRegistry.name.not_in(all_packages)
        ))

        # Cleanup orphaned system tools, APIs, and frontend assets
        for category, current_names, label in [
            (DependencyCategory.SYSTEM.value, current_system_tool_names, "system tool"),
            (DependencyCategory.API.value, current_api_names, "API"),
            (DependencyCategory.STATIC.value, current_asset_names, "frontend asset"),
        ]:
            await session.execute(delete(DependencyRegistry).where(
                DependencyRegistry.category == category,
                DependencyRegistry.name.not_in(current_names)
            ))

        # Upsert Packages
        for pkg_name in all_packages:
            stmt = select(DependencyRegistry).where(DependencyRegistry.name == pkg_name)
            res = await session.execute(stmt)
            all_existing = res.scalars().all()

            if len(all_existing) > 1:
                print(f"⚠️  Dedup: Found {len(all_existing)} duplicate rows for package '{pkg_name}', removing extras...")
                for dup in all_existing[1:]:
                    await session.delete(dup)
            existing = all_existing[0] if all_existing else None

            links = DEPENDENCY_URLS.get(pkg_name)

            if existing:
                # Update category if it was previously mis-identified
                if existing.category != DependencyCategory.PACKAGE.value:
                    existing.category = DependencyCategory.PACKAGE.value

                # Update links if available
                if links:
                    existing.links = links
                session.add(existing)
            else:
                session.add(DependencyRegistry(
                    name=pkg_name, category=DependencyCategory.PACKAGE.value,
                    status=DependencyStatus.NATIVE.value, license="Review Required", citation="Platform Native",
                    links=links
                ))

        # --- 2. SEED SYSTEM TOOLS ---
        print(f"🛠️ Seeding {len(SYSTEM_TOOLS)} system tools...")
        for tool in SYSTEM_TOOLS:
            stmt = select(DependencyRegistry).where(DependencyRegistry.name == tool["name"])
            res = await session.execute(stmt)
            all_existing = res.scalars().all()

            if len(all_existing) > 1:
                print(f"⚠️  Dedup: Found {len(all_existing)} duplicate rows for system tool '{tool['name']}', removing extras...")
                for dup in all_existing[1:]:
                    await session.delete(dup)
            existing = all_existing[0] if all_existing else None

            links = DEPENDENCY_URLS.get(tool["name"])

            if existing:
                # Ensure correct category and license for core system tools
                existing.category = DependencyCategory.SYSTEM.value
                existing.license = tool["license"]
                existing.citation = tool["citation"]
                if links:
                    existing.links = links
                session.add(existing)
            else:
                session.add(DependencyRegistry(
                    name=tool["name"], category=DependencyCategory.SYSTEM.value,
                    status=DependencyStatus.NATIVE.value, license=tool["license"], citation=tool["citation"],
                    links=links
                ))

        # --- 3. SEED APIS ---
        print(f"🌐 Seeding {len(PLATFORM_APIS)} platform APIs...")
        for api_item in PLATFORM_APIS:
            stmt = select(DependencyRegistry).where(DependencyRegistry.name == api_item["name"])
            res = await session.execute(stmt)
            all_existing = res.scalars().all()

            if len(all_existing) > 1:
                print(f"⚠️  Dedup: Found {len(all_existing)} duplicate rows for API '{api_item['name']}', removing extras...")
                for dup in all_existing[1:]:
                    await session.delete(dup)
            existing = all_existing[0] if all_existing else None

            links = DEPENDENCY_URLS.get(api_item["name"])

            if existing:
                existing.category = DependencyCategory.API.value
                existing.license = api_item["license"]
                existing.citation = api_item["citation"]
                if links:
                    existing.links = links
                session.add(existing)
            else:
                session.add(DependencyRegistry(
                    name=api_item["name"], category=DependencyCategory.API.value,
                    status=DependencyStatus.APPROVED.value, license=api_item["license"], citation=api_item["citation"],
                    links=links
                ))

        # --- 4. SEED FRONTEND ASSETS ---
        print(f"🎨 Seeding {len(FRONTEND_ASSETS)} frontend assets...")
        for asset in FRONTEND_ASSETS:
            stmt = select(DependencyRegistry).where(DependencyRegistry.name == asset["name"])
            res = await session.execute(stmt)
            all_existing = res.scalars().all()

            if len(all_existing) > 1:
                print(f"⚠️  Dedup: Found {len(all_existing)} duplicate rows for asset '{asset['name']}', removing extras...")
                for dup in all_existing[1:]:
                    await session.delete(dup)
            existing = all_existing[0] if all_existing else None

            links = DEPENDENCY_URLS.get(asset["name"])

            if existing:
                existing.category = DependencyCategory.STATIC.value
                existing.license = asset["license"]
                existing.citation = asset["citation"]
                if links:
                    existing.links = links
                session.add(existing)
            else:
                session.add(DependencyRegistry(
                    name=asset["name"], category=DependencyCategory.STATIC.value,
                    status=DependencyStatus.NATIVE.value, license=asset["license"], citation=asset["citation"],
                    links=links
                ))

        await session.commit()
        print("✅ Dependency seeding complete.")

if __name__ == "__main__":
    asyncio.run(seed_dependencies())
