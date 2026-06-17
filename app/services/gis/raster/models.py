"""Internal models for raster processing semantics."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict


@dataclass
class RasterArtifact:
    """Processed raster plus asset/file metadata."""

    optimized_path: Path
    asset_metadata: Dict[str, Any]


@dataclass
class RasterPreprocessResult:
    """Structured output used by preprocess_asset to register raster results."""

    artifact: RasterArtifact
    artifacts: list[Dict[str, Any]] = field(default_factory=list)
