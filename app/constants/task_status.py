from enum import Enum


class TaskStatus(str, Enum):
    PENDING = "PENDING"
    PROGRESS = "PROGRESS"
    SUCCESS = "SUCCESS"
    FAILURE = "FAILURE"
    CANCELLED = "CANCELLED"


ACTIVE_STATUSES = {
    TaskStatus.PENDING.value,
    TaskStatus.PROGRESS.value,
}

TERMINAL_STATUSES = {
    TaskStatus.SUCCESS.value,
    TaskStatus.FAILURE.value,
    TaskStatus.CANCELLED.value,
}

VALID_STATES = ACTIVE_STATUSES | TERMINAL_STATUSES
