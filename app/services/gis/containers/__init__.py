"""Structured geospatial container preprocessing."""

from typing import TYPE_CHECKING

__all__ = [
    "ContainerPreprocessResult",
    "merge_container_child_manifest_item",
    "preprocess_container_asset",
    "preprocess_filegdb_child_asset",
]

if TYPE_CHECKING:
    from .pipeline import (
        ContainerPreprocessResult,
        merge_container_child_manifest_item,
        preprocess_container_asset,
        preprocess_filegdb_child_asset,
    )


def __getattr__(name: str):
    if name in __all__:
        from . import pipeline

        return getattr(pipeline, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
