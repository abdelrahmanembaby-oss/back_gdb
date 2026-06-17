"""Internal models for vector processing semantics."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional


@dataclass
class VectorLayerSourceInfo:
    """Metadata discovered from the uploaded source before conversion."""

    layer_name: str
    geometry_types: List[str]
    crs: Optional[str]
    feature_count: Optional[int]
    bounds: Optional[List[float]]
    bounds_wgs84: Optional[List[float]]
    schema: Dict[str, Any] = field(default_factory=dict)
    is_spatial: bool = True


@dataclass
class VectorDiscoveryResult:
    """Top-level shape of a source vector asset before preprocessing."""

    source_name: str
    driver: str
    layers: List[VectorLayerSourceInfo] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)


@dataclass
class VectorLayerArtifact:
    """Processed vector layer plus its asset/file metadata."""

    layer_name: str
    optimized_path: Path
    asset_metadata: Dict[str, Any]
    data_file_metadata: Dict[str, Any]
    feature_count: int
    pmtiles_path: Optional[Path] = None
    viz_file_metadata: Optional[Dict[str, Any]] = None


@dataclass
class VectorPreprocessResult:
    """Structured output used by preprocess_asset to register vector results."""

    artifacts: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class PreparedVectorArtifact:
    """Canonical vector output prepared for publish and optional viz generation."""

    data_path: Path
    layer_name: str
    asset_metadata: Dict[str, Any]
    schema_names: List[str] = field(default_factory=list)
    feature_count: int = 0
    normalized: bool = False
    has_fid: bool = False
