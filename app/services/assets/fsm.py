"""Asset status FSM — the single authority for status transitions.

All status changes (except bulk reaper tombstones) must go through
AssetService.update_status(), which calls validate_transition() here.
"""

from app.models.files import AssetStatus

# Valid forward transitions. Same-state (idempotent) is always allowed.
VALID_TRANSITIONS: dict[AssetStatus, set[AssetStatus]] = {
    AssetStatus.UPLOADING: {
        AssetStatus.PENDING_INGEST,
        AssetStatus.SCOUTING,
        AssetStatus.PROCESSING,
        AssetStatus.ACTION_REQUIRED,
        AssetStatus.READY,
        AssetStatus.FAILED,
        AssetStatus.CANCELLED,
    },
    AssetStatus.PENDING_INGEST: {
        AssetStatus.SCOUTING,
        AssetStatus.READY,
        AssetStatus.FAILED,
        AssetStatus.CANCELLED,
    },
    AssetStatus.SCOUTING: {
        AssetStatus.PROCESSING,
        AssetStatus.ACTION_REQUIRED,
        AssetStatus.READY,
        AssetStatus.FAILED,
        AssetStatus.CANCELLED,
    },
    AssetStatus.PROCESSING: {
        AssetStatus.ACTION_REQUIRED,
        AssetStatus.READY,
        AssetStatus.FAILED,
        AssetStatus.CANCELLED,
    },
    AssetStatus.ACTION_REQUIRED: {
        AssetStatus.PROCESSING,
        AssetStatus.READY,
        AssetStatus.FAILED,
        AssetStatus.CANCELLED,
    },
    # Terminal states — no further transitions allowed via update_status().
    # The reaper's bulk SQL tombstone (CANCELLED) bypasses this intentionally.
    AssetStatus.READY: set(),
    AssetStatus.FAILED: set(),
    AssetStatus.CANCELLED: set(),
}


class InvalidTransitionError(Exception):
    def __init__(self, from_status: AssetStatus, to_status: AssetStatus) -> None:
        super().__init__(
            f"Invalid asset status transition: {from_status} → {to_status}"
        )
        self.from_status = from_status
        self.to_status = to_status


def validate_transition(current: AssetStatus, target: AssetStatus) -> None:
    """Raise InvalidTransitionError if the transition is not allowed.

    Same-state transitions are always permitted (idempotent updates).
    """
    if current == target:
        return
    allowed = VALID_TRANSITIONS.get(current, set())
    if target not in allowed:
        raise InvalidTransitionError(current, target)
