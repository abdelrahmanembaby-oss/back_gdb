# Choropleth Paint Expression Generations & Migration

## Background

The `MapConfig.config.maplibre.layers[*].paint` expressions for thematic/choropleth maps have evolved through three formats as the backend was hardened for null safety. Old configs remain in the DB and are upgraded at render time by the frontend's `buildSafePaint`. When you're ready to clean this up, run the migration below to normalise all configs to Gen 3 and delete the frontend compat layer.

---

## The Three Generations

### Gen 1 — Raw feature-state (pre `86b34e40`, ~Mar 2026)

```json
{
  "fill-color": ["step", ["feature-state", "value"], "#c1", 10.5, "#c2", 25.3, "#c3"],
  "fill-opacity": 0.7
}
```

- `fill-color` input is bare `["feature-state", "value"]` — null-unsafe, MapLibre throws on null
- `fill-opacity` is a static float — features without data stay visible at wrong color

---

### Gen 2 — Coalesced color, `!=` opacity (between `86b34e40` and backend hotfix `57dea84e`, ~Apr–May 2026)

```json
{
  "fill-color": ["step", ["coalesce", ["to-number", ["feature-state", "value"]], -999999999], "#c1", 10.5, "#c2"],
  "fill-opacity": ["case", ["!=", ["feature-state", "value"], null], 0.7, 0]
}
```

- `fill-color` input is null-safe via coalesce sentinel
- `fill-opacity` uses `["!=", value, null]` — MapLibre strict-mode throws `Cannot compare types 'number' and 'null'` when value is a real number

---

### Gen 3 — Current (post `57dea84e`, May 2026+)

```json
{
  "fill-color": ["step", ["coalesce", ["to-number", ["feature-state", "value"]], -999999999], "#c1", 10.5, "#c2"],
  "fill-opacity": ["case", ["boolean", ["feature-state", "has_value"], false], 0.7, 0]
}
```

- `fill-color` input is null-safe via coalesce sentinel
- `fill-opacity` uses `has_value` feature-state flag — no type-comparison errors
- Feature state set as `{ value: <number>, has_value: true }` for features with data

---

## What the Frontend Does Today

`buildSafePaint` in `ThematicLayer.tsx` upgrades at render time:

| Detected pattern | Action |
|---|---|
| `["!=", ["feature-state", "value"], null]` in any property | → replaced with `["boolean", ["feature-state", "has_value"], false]` |
| `["coalesce", ["to-number", ["feature-state", ...]]]` | → returned as-is (idempotent guard, no double-wrap) |
| `["coalesce", ["feature-state", "value"], ...]` | → returned as-is (idempotent guard) |
| bare `["feature-state", "value"]` | → wrapped with coalesce + sentinel |
| static float opacity when color is dynamic | → upgraded to `["case", HAS_VALUE_EXPR, <float>, 0]` |

---

## Migration Script (run when ready to clean up frontend compat)

```python
#!/usr/bin/env python3
"""
Migrate all MapConfig paint expressions to Gen 3 format.

Usage:
    python scripts/manual/migrate_choropleth_paint.py --dry-run   # preview only
    python scripts/manual/migrate_choropleth_paint.py             # apply
"""
from __future__ import annotations

import argparse
import asyncio
import copy
from typing import Any

from app.services.database import database_service
from app.core.logging import logger

MISSING_NUMERIC_VALUE = -999999999.0
MISSING_CATEGORICAL_VALUE = "__griidai_missing__"
HAS_VALUE_EXPR = ["boolean", ["feature-state", "has_value"], False]


def _upgrade_expression(value: Any, map_type: str) -> Any:
    """Recursively upgrade a paint expression to Gen 3 format."""
    if not isinstance(value, list):
        return value

    # Gen 2 opacity: ["!=", ["feature-state", "value"], null] -> HAS_VALUE_EXPR
    if (
        value[0] in ("!=", "==")
        and isinstance(value[1], list)
        and value[1][0] == "feature-state"
        and value[1][1] == "value"
        and (len(value) < 3 or value[2] is None)
    ):
        return HAS_VALUE_EXPR

    # Already Gen 3 coalesced numeric — leave alone
    if (
        value[0] == "coalesce"
        and isinstance(value[1], list)
        and value[1][0] == "to-number"
        and isinstance(value[1][1], list)
        and value[1][1][0] == "feature-state"
    ):
        return value

    # Already Gen 3 coalesced categorical — leave alone
    if (
        value[0] == "coalesce"
        and isinstance(value[1], list)
        and value[1][0] == "feature-state"
        and value[1][1] == "value"
    ):
        return value

    # Gen 1 bare feature-state reference — wrap with coalesce sentinel
    if value[0] == "feature-state" and len(value) == 2 and value[1] == "value":
        if map_type == "categorical":
            return ["coalesce", value, MISSING_CATEGORICAL_VALUE]
        return ["coalesce", ["to-number", value], MISSING_NUMERIC_VALUE]

    return [_upgrade_expression(entry, map_type) for entry in value]


def _upgrade_paint(paint: dict, map_type: str) -> dict:
    """Upgrade a single layer's paint dict."""
    result = {}
    for key, val in paint.items():
        result[key] = _upgrade_expression(val, map_type)

    color_keys = {"fill": "fill-color", "line": "line-color", "circle": "circle-color"}
    opacity_keys = {"fill": "fill-opacity", "line": "line-opacity", "circle": "circle-opacity"}

    # Detect layer type from paint keys
    layer_type = None
    if "fill-color" in result:
        layer_type = "fill"
    elif "line-color" in result:
        layer_type = "line"
    elif "circle-color" in result:
        layer_type = "circle"

    if layer_type:
        color_key = color_keys[layer_type]
        opacity_key = opacity_keys[layer_type]
        color_val = result.get(color_key)
        opacity_val = result.get(opacity_key)
        # Gen 1: static float opacity on a dynamic color layer
        if isinstance(color_val, list) and (isinstance(opacity_val, (int, float)) or opacity_val is None):
            result[opacity_key] = ["case", HAS_VALUE_EXPR, opacity_val if opacity_val is not None else 1, 0]

    return result


def upgrade_config(config: dict) -> tuple[dict, bool]:
    """Return upgraded config and whether it changed."""
    updated = copy.deepcopy(config)
    map_type = (config.get("map_type") or config.get("legend", {}).get("type") or "binned").lower()
    layers = updated.get("maplibre", {}).get("layers", [])
    changed = False

    for layer in layers:
        original_paint = layer.get("paint") or {}
        upgraded_paint = _upgrade_paint(original_paint, map_type)
        if upgraded_paint != original_paint:
            layer["paint"] = upgraded_paint
            changed = True

    return updated, changed


async def run(dry_run: bool) -> None:
    from sqlalchemy import select
    from app.models.visualization import MapConfig

    async with database_service.get_session_maker() as db:
        result = await db.execute(select(MapConfig).where(MapConfig.deleted_at.is_(None)))
        configs = result.scalars().all()

    total = len(configs)
    upgraded = 0

    async with database_service.get_session_maker() as db:
        for cfg in configs:
            new_config, changed = upgrade_config(dict(cfg.config or {}))
            if changed:
                upgraded += 1
                logger.info(f"{'[DRY RUN] Would upgrade' if dry_run else 'Upgrading'} MapConfig {cfg.id}")
                if not dry_run:
                    cfg.config = new_config
                    db.add(cfg)
        if not dry_run:
            await db.commit()

    print(f"\n{'[DRY RUN] ' if dry_run else ''}Done: {upgraded}/{total} configs {'would be' if dry_run else ''} upgraded.")
    if upgraded == 0:
        print("All configs are already Gen 3. Safe to delete frontend compat layer.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    asyncio.run(run(dry_run=args.dry_run))
```

---

## After Running the Migration

Once `--dry-run` shows 0 configs to upgrade, you can delete:

- `sanitizeFeatureStateExpression` function in `ThematicLayer.tsx`
- The `MISSING_NUMERIC_VALUE`, `MISSING_CATEGORICAL_VALUE` constants
- The `buildSafePaint` static-opacity upgrade block
- Simplify `buildSafePaint` to just pass `mlLayer.paint` directly (or remove it entirely)
