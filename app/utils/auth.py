"""This file contains the authentication utilities for the application."""

import re
from datetime import (
    UTC,
    datetime,
    timedelta,
)
from typing import Optional, Tuple
from uuid import UUID

from jose import (
    JWTError,
    jwt,
)
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import settings
from app.core.logging import logger
from app.schemas.auth import Token
from app.utils.sanitization import sanitize_string
from hashlib import sha256

security = HTTPBearer()


def build_session_details(request: Request, location_data: Optional[dict] = None) -> dict:
    """Build a structured dictionary for the UserAuthSession.details JSONB column."""
    from user_agents import parse
    
    user_agent_str = request.headers.get("user-agent")
    client_ip = request.client.host if request.client else "127.0.0.1"
    
    device_name = "Unknown Browser"
    if user_agent_str:
        try:
            ua = parse(user_agent_str)
            browser = ua.browser.family
            os = ua.os.family
            device_name = f"{browser} on {os}"
            if ua.is_mobile:
                device_name += " (Mobile)"
        except Exception:
            pass
            
    return {
        "ip": client_ip,
        "user_agent": user_agent_str,
        "device_name": device_name,
        "location": location_data or {}
    }


def hash_token(token: str) -> str:
    """Hashes a token using SHA256."""
    return sha256(token.encode("utf-8")).hexdigest()


def create_access_token(
    user_id: str,
    auth_session_id: Optional[str] = None,
    expires_delta: Optional[timedelta] = None
) -> Token:
    """Create a new access token for a user.

    Args:
        user_id: The unique ID of the user.
        auth_session_id: The unique ID of the AuthSession.
        expires_delta: Optional expiration time delta.

    Returns:
        Token: The generated access token.
    """
    if expires_delta:
        expire = datetime.now(UTC) + expires_delta
    else:
        expire = datetime.now(UTC) + timedelta(days=settings.auth.jwt_access_token_expire_days)

    to_encode = {
        "sub": user_id,
        "exp": expire,
        "iat": datetime.now(UTC),
        "jti": sanitize_string(f"{user_id}-{datetime.now(UTC).timestamp()}"),
    }

    if auth_session_id:
        to_encode["sid"] = auth_session_id

    encoded_jwt = jwt.encode(to_encode, settings.auth.jwt_secret_key, algorithm="HS256")

    logger.info("token_created", user_id=user_id, session_id=auth_session_id, expires_at=expire.isoformat())

    return Token(access_token=encoded_jwt, expires_at=expire)


def verify_token(token: str) -> Tuple[Optional[str], Optional[str]]:
    """Verify a JWT token and return (user_id, session_id).

    Args:
        token: The JWT token to verify.

    Returns:
        Tuple[Optional[str], Optional[str]]: (user_id, session_id) if valid, (None, None) otherwise.

    Raises:
        ValueError: If the token format is invalid
    """
    if not token or not isinstance(token, str):
        logger.warning("token_invalid_format")
        raise ValueError("Token must be a non-empty string")

    # Basic format validation before attempting decode
    if not re.match(r"^[A-Za-z0-9-_]+\.[A-Za-z0-9-_]+\.[A-Za-z0-9-_]+$", token):
        logger.warning("token_suspicious_format")
        raise ValueError("Token format is invalid - expected JWT format")

    try:
        payload = jwt.decode(token, settings.auth.jwt_secret_key, algorithms=["HS256"])
        user_id: str = payload.get("sub")
        session_id: str = payload.get("sid")

        if user_id is None:
            logger.warning("token_missing_sub")
            return None, None

        logger.info("token_verified", user_id=user_id, session_id=session_id)
        return user_id, session_id

    except JWTError as e:
        logger.error("token_verification_failed", error=str(e))
        return None, None


def create_refresh_token(
    user_id: str,
    auth_session_id: Optional[str] = None,
    expires_delta: Optional[timedelta] = None
) -> Token:
    """Create a new refresh token for a user.

    Args:
        user_id: The unique ID of the user.
        auth_session_id: The unique ID of the AuthSession.
        expires_delta: Optional expiration time delta.

    Returns:
        Token: The generated refresh token.
    """
    if expires_delta:
        expire = datetime.now(UTC) + expires_delta
    else:
        expire = datetime.now(UTC) + timedelta(days=settings.auth.jwt_refresh_token_expire_days)

    to_encode = {
        "sub": user_id,
        "exp": expire,
        "iat": datetime.now(UTC),
        "jti": sanitize_string(f"refresh-{user_id}-{datetime.now(UTC).timestamp()}"),
        "type": "refresh",  # mark it explicitly
    }

    if auth_session_id:
        to_encode["sid"] = auth_session_id

    encoded_jwt = jwt.encode(to_encode, settings.auth.jwt_secret_key, algorithm="HS256")

    logger.info("refresh_token_created", user_id=user_id, session_id=auth_session_id, expires_at=expire.isoformat())

    return Token(access_token=encoded_jwt, expires_at=expire)


def verify_refresh_token(token: str) -> Tuple[Optional[str], Optional[str]]:
    """Verify a refresh token and return (user_id, session_id).

    Args:
        token: The refresh JWT to verify.

    Returns:
        Tuple[Optional[str], Optional[str]]: (user_id, session_id) if valid, (None, None) otherwise.

    Raises:
        ValueError: If the token format is invalid
    """
    if not token or not isinstance(token, str):
        logger.warning("refresh_token_invalid_format")
        raise ValueError("Token must be a non-empty string")

    if not re.match(r"^[A-Za-z0-9-_]+\.[A-Za-z0-9-_]+\.[A-Za-z0-9-_]+$", token):
        logger.warning("refresh_token_suspicious_format")
        raise ValueError("Token format is invalid - expected JWT format")

    try:
        payload = jwt.decode(token, settings.auth.jwt_secret_key, algorithms=["HS256"])

        if payload.get("type") != "refresh":
            logger.warning("refresh_token_wrong_type")
            return None, None

        user_id: str = payload.get("sub")
        session_id: str = payload.get("sid")

        if user_id is None:
            logger.warning("refresh_token_missing_user_id")
            return None, None

        logger.info("refresh_token_verified", user_id=user_id, session_id=session_id)
        return user_id, session_id

    except JWTError as e:
        logger.error("refresh_token_verification_failed", error=str(e))
        return None, None


def create_password_reset_token(user_id: str, expires_delta: Optional[timedelta] = None) -> Token:
    """Create a new password reset token for a user.

    Args:
        user_id: The unique ID of the user.
        expires_delta: Optional expiration time delta.

    Returns:
        Token: The generated password reset token.
    """
    if expires_delta:
        expire = datetime.now(UTC) + expires_delta
    else:
        expire = datetime.now(UTC) + timedelta(hours=settings.auth.jwt_password_reset_token_expire_hours)

    to_encode = {
        "sub": user_id,
        "exp": expire,
        "iat": datetime.now(UTC),
        "jti": sanitize_string(f"password_reset-{user_id}-{datetime.now(UTC).timestamp()}"),
        "type": "password_reset",  # mark it explicitly
    }

    encoded_jwt = jwt.encode(to_encode, settings.auth.jwt_secret_key, algorithm="HS256")

    logger.info("password_reset_token_created", user_id=user_id, expires_at=expire.isoformat())

    return Token(access_token=encoded_jwt, expires_at=expire)


def verify_internal_task_update_token(internal_token: str | None) -> None:
    """Verify the internal task update token.

    Args:
        internal_token: The token provided in the request header.

    Raises:
        ValueError: If the token is invalid or missing.
    """
    expected = settings.auth.internal_task_update_token
    if expected:
        if not internal_token or internal_token != expected:
            raise ValueError("Invalid internal task update token")
    else:
        logger.warning("internal_task_update_token_not_configured")


def require_role(*allowed_roles: str):
    """Dependency factory that requires user to have one of the specified roles.

    Args:
        *allowed_roles: Variable number of role names (e.g., 'admin', 'super_admin')

    Returns:
        Callable: FastAPI dependency that validates user has required role

    Example:
        @router.get("/admin-only")
        async def admin_endpoint(user: User = Depends(require_role("admin", "super_admin"))):
            ...
    """
    async def role_checker(credentials: HTTPAuthorizationCredentials = Depends(security)):
        from app.services.database import database_service

        try:
            token = sanitize_string(credentials.credentials)
            user_id, session_id = verify_token(token)
            if user_id is None:
                logger.error("invalid_token_role_check", token_part=token[:10] + "...")
                raise HTTPException(
                    status_code=401,
                    detail="Invalid authentication credentials",
                    headers={"WWW-Authenticate": "Bearer"},
                )

            try:
                user_uuid = UUID(user_id)
            except ValueError:
                logger.error("invalid_token_subject_uuid", user_id=user_id)
                raise HTTPException(
                    status_code=401,
                    detail="Invalid authentication credentials",
                    headers={"WWW-Authenticate": "Bearer"},
                )

            user = await database_service.get_user(user_uuid)
            if user is None:
                logger.error("user_not_found_role_check", user_id=user_id)
                raise HTTPException(
                    status_code=404,
                    detail="User not found",
                    headers={"WWW-Authenticate": "Bearer"},
                )

            # Get user roles
            user_roles = await database_service.get_user_roles(user_uuid)

            # Check if user has any of the allowed roles
            if not any(role in user_roles for role in allowed_roles):
                logger.warning(
                    "insufficient_permissions",
                    user_id=user_id,
                    user_roles=user_roles,
                    required_roles=allowed_roles
                )
                raise HTTPException(
                    status_code=403,
                    detail="Insufficient permissions. Admin access required.",
                )

            return user

        except ValueError as ve:
            logger.error("token_validation_failed_role_check", error=str(ve), exc_info=True)
            raise HTTPException(
                status_code=422,
                detail="Invalid token or UUID format",
                headers={"WWW-Authenticate": "Bearer"},
            )

    return role_checker
