from enum import Enum


class UserRole(str, Enum):
    """User role definitions."""

    ADMIN = "admin"
    SUPER_ADMIN = "super_admin"
    DEVELOPER = "developer"


ALL_ROLES = {
    UserRole.ADMIN.value,
    UserRole.SUPER_ADMIN.value,
    UserRole.DEVELOPER.value,
}

ADMIN_ROLES = {
    UserRole.ADMIN.value,
    UserRole.SUPER_ADMIN.value,
}
