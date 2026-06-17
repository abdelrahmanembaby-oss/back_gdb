import logging
from typing import List, Dict, Optional

logger = logging.getLogger(__name__)


class DiscoveryService:
    """Centralized service for inferring task dependencies and assets from code."""

    @staticmethod
    def infer_asset_ids(
        code: str,
        session_asset_ids: List[str],
        declared_ids: List[str] = None,
        alias_map: Optional[Dict[str, str]] = None,
    ) -> List[str]:
        """Merge declared asset_ids with IDs inferred from code.

        Scans the code string for every known session alias and resolves matches
        to their canonical asset UUIDs. Only IDs present in session_asset_ids are
        returned.

        Priority: declared > alias scan (by first appearance in alias_map iteration).
        """
        alias_map = {str(k).lower(): str(v).lower() for k, v in (alias_map or {}).items()}
        declared = [alias_map.get(str(aid).lower(), str(aid).lower()) for aid in (declared_ids or [])]
        session_ids = {str(aid).lower() for aid in session_asset_ids}

        seen = set(declared)
        inferred: List[str] = []

        code_lower = code.lower() if code else ""
        for alias_lower, asset_uuid in alias_map.items():
            if alias_lower in code_lower and asset_uuid in session_ids and asset_uuid not in seen:
                seen.add(asset_uuid)
                inferred.append(asset_uuid)

        if inferred:
            logger.info(
                "Discovery: Inferred %d asset dependency(s) from alias scan.", len(inferred)
            )

        return declared + inferred


discovery_service = DiscoveryService()
