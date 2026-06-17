"""Authentication and authorization endpoints for the API.

This module provides endpoints for user registration, login, session management,
and token verification.
"""

from fastapi import (
    APIRouter,
    Depends,
    Form,
    HTTPException,
    Request,
    Response,
)
from app.utils.serialization import json_dumps, json_loads
from typing import Optional
from fastapi.security import (
    HTTPAuthorizationCredentials,
    HTTPBearer,
)

from app.core.config import settings
from app.constants.async_runtime import ACTIVE_SESSION_REFRESH_THRESHOLD
from app.core.limiter import limiter, get_dynamic_auth_limit
from app.core.logging import logger
from app.models.user import User
from app.models.auth_session import UserAuthSession
import uuid
import secrets
from uuid import UUID
from datetime import datetime, timezone, timedelta
from app.schemas.auth import (
    UserCreate,
    TokenPair,
    AuthResponse,
    UserResponse,
    ForgotPasswordRequest,
    ForgotPasswordResponse,
    ResetPasswordRequest,
    ResetPasswordResponse,
    InviteValidationRequest,
    InviteValidationResponse,
)
from app.services.database import database_service
from app.utils.auth import (
    create_access_token,
    create_refresh_token,
    create_password_reset_token,
    verify_token,
    verify_refresh_token,
    hash_token,
    build_session_details,
)
from app.utils.sanitization import (
    sanitize_email,
    sanitize_string,
    validate_password_strength,
)
from app.core.celery.tasks import send_email_task
from app.services.email_service import render_email
from app.services.otp_service import otp_service
from app.services.referral_service import referral_service
from app.services.active_session_tracker import ensure_active_session, remove_active_session
from app.core.redis import get_redis_client
from app.schemas.auth import OTPRequest
from fastapi.responses import RedirectResponse
from app.utils.google_auth import get_google_auth_url, get_google_tokens, get_google_user_info
import urllib.parse

router = APIRouter()
security = HTTPBearer()
db_service = database_service


@router.get("/google/login")
@limiter.limit(get_dynamic_auth_limit)
async def google_login(request: Request, revoke_session_id: Optional[str] = None, ref: Optional[str] = None, invite: Optional[str] = None):
    """Start the Google OAuth login flow."""
    logger.info(f"OAUTH_DEBUG: Using Redirect URI: {settings.auth.google_redirect_uri}")

    state = str(uuid.uuid4())
    state_data = {"valid": "1"}
    if revoke_session_id:
        state_data["revoke_session_id"] = revoke_session_id
    if ref:
        state_data["referral_code"] = ref
    if invite:
        state_data["invite_code"] = invite

    redis = get_redis_client(async_mode=True)
    await redis.set(f"auth:state:{state}", json_dumps(state_data), ex=600)

    auth_url = get_google_auth_url(state)
    return RedirectResponse(url=auth_url)


def _google_error_redirect(message: str) -> RedirectResponse:
    frontend_url = settings.app.frontend_url.rstrip("/")
    params = urllib.parse.urlencode({"tab": "login", "google_error": message})
    return RedirectResponse(url=f"{frontend_url}/signup?{params}")


@router.get("/google/callback")
async def google_callback(request: Request, code: str, state: str):
    """Handle the Google OAuth callback."""
    redis = get_redis_client(async_mode=True)
    state_raw = await redis.get(f"auth:state:{state}")
    if not state_raw:
        return _google_error_redirect("Sign-in session expired. Please try again.")

    state_data = json_loads(state_raw)
    revoke_session_id = state_data.get("revoke_session_id")
    ref_code = state_data.get("referral_code")
    invite_code = state_data.get("invite_code")
    await redis.delete(f"auth:state:{state}")

    try:
        tokens = await get_google_tokens(code)
        access_token = tokens["access_token"]
        user_info = await get_google_user_info(access_token)
    except Exception as e:
        logger.error(f"google_auth_failed: {e}")
        return _google_error_redirect("Failed to authenticate with Google. Please try again.")

    email = user_info["email"]
    google_id = user_info["sub"]
    first_name = user_info.get("given_name", "")
    last_name = user_info.get("family_name", "")
    picture = user_info.get("picture", "")

    user = await db_service.get_user_by_email(email)

    async with db_service.get_session_maker() as db_session:
        if not user:
            # 🛑 INVITE ONLY CHECK
            from app.services.invite_code_service import invite_code_service
            if not invite_code:
                logger.warning(f"unauthorized_signup_attempt: No invite code provided for {email}")
                return _google_error_redirect(
                    "This email isn't registered. GriidAi is invite-only — use the invitation link you received to sign up."
                )

            invite = await invite_code_service.validate_code(invite_code)
            if not invite:
                logger.warning(f"invalid_invite_code_attempt: {invite_code} for {email}")
                return _google_error_redirect(
                    "Your invitation link has already been used or expired. Please request a new one."
                )

            new_ref_code = await referral_service.generate_unique_referral_code()
            user = User(
                email=email,
                first_name=first_name,
                last_name=last_name,
                google_id=google_id,
                profile_picture=picture,
                is_active=True,
                referral_code=new_ref_code,
                current_credit_balance=0.0
            )
            db_session.add(user)
            await db_session.flush()
            await db_session.refresh(user)
            logger.info(f"new_user_via_google: {email} using invite {invite_code}")
            # Consume the invite
            invite_consumed = await invite_code_service.mark_code_as_used(invite_code, user.id, session=db_session)
            if not invite_consumed:
                raise HTTPException(
                    status_code=409,
                    detail="Invite code was already used. Please request a new invitation link."
                )

            # Referral feature is temporarily disabled (1-2 weeks)
            """
            if ref_code:
                client_ip = request.client.host if request.client else "127.0.0.1"
                user_agent = request.headers.get("user-agent")
                await referral_service.create_referral_attribution(
                    user.id, ref_code, signup_ip=client_ip, device_fingerprint=user_agent, session=db_session
                )
            """

            await db_session.commit()
        else:
            # Existing account: link Google if not already linked and the email matches.
            if user.google_id and user.google_id != google_id:
                logger.warning(f"google_id_mismatch: User {user.id} ({email}) attempted login with different google_id")
                return _google_error_redirect(
                    "This account is linked to a different Google profile. Please contact support."
                )

            if not user.google_id:
                user.google_id = google_id
                logger.info(f"existing_user_google_linked_success: {email}")

            user.profile_picture = picture
            db_session.add(user)
            await db_session.flush()

        from app.services.session_service import session_service
        from app.utils.geo_ip import resolve_ip_location

        client_ip = request.client.host if request.client else "127.0.0.1"
        location_data = await resolve_ip_location(client_ip)

        if revoke_session_id:
            await session_service.revoke_session(revoke_session_id, user.id)
            logger.info(f"Auth: User {user.id} revoked session {revoke_session_id} during Google login.")

        await session_service.validate_session_constraints(
            user_id=user.id,
            new_location=location_data
        )


        session_id = str(uuid.uuid4())
        refresh_expiry = datetime.now(timezone.utc) + timedelta(days=settings.auth.jwt_refresh_token_expire_days)

        auth_session = UserAuthSession(
            id=UUID(session_id),
            user_id=user.id,
            details=build_session_details(request, location_data),
            expires_at=refresh_expiry,
        )
        db_session.add(auth_session)
        await db_session.commit()

    access_token_obj = create_access_token(str(user.id), auth_session_id=session_id)
    refresh_token_obj = create_refresh_token(str(user.id), auth_session_id=session_id)

    ticket = secrets.token_urlsafe(32)
    redis_ticket = get_redis_client(async_mode=True)
    await redis_ticket.set(
        f"auth:google:ticket:{ticket}",
        json_dumps(
            {
                "access_token": access_token_obj.access_token,
                "refresh_token": refresh_token_obj.access_token,
                "token_type": "bearer",
                "expires_at": access_token_obj.expires_at.isoformat(),
                "refresh_expires_at": refresh_token_obj.expires_at.isoformat(),
            }
        ),
        ex=300,
    )

    frontend_url = f"{settings.app.frontend_url}/auth/callback"
    redirect_params = urllib.parse.urlencode({"ticket": ticket})

    return RedirectResponse(url=f"{frontend_url}?{redirect_params}")


@router.get("/google/exchange", response_model=TokenPair)
async def google_exchange(ticket: str):
    """Exchange a one-time Google OAuth ticket for tokens."""
    redis = get_redis_client(async_mode=True)
    raw = await redis.get(f"auth:google:ticket:{ticket}")
    if not raw:
        raise HTTPException(status_code=400, detail="Invalid or expired OAuth ticket")

    await redis.delete(f"auth:google:ticket:{ticket}")
    token_data = json_loads(raw)
    return TokenPair(**token_data)


@router.post("/invite/validate", response_model=InviteValidationResponse)
async def validate_invite(payload: InviteValidationRequest):
    """Validate whether an invite code exists and is still pending."""
    from app.services.invite_code_service import invite_code_service

    invite = await invite_code_service.validate_code(payload.code)
    return InviteValidationResponse(valid=invite is not None)


async def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(HTTPBearer(auto_error=False)),
) -> User:
    """Get the current authenticated user."""
    try:
        token = credentials.credentials if credentials else None

        if not token:
            logger.error("no_token_provided")
            raise HTTPException(
                status_code=401,
                detail="Not authenticated",
                headers={"WWW-Authenticate": "Bearer"},
            )

        token = sanitize_string(token)
        user_id, session_id = verify_token(token)

        if user_id is None:
            logger.error("invalid_token", token_part=token[:10] + "...")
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

        user = await db_service.get_user(user_uuid)

        if user is None:
            logger.error("user_not_found", user_id=user_id)
            raise HTTPException(
                status_code=404,
                detail="User not found",
                headers={"WWW-Authenticate": "Bearer"},
            )

        if not user.is_active:
            logger.warning("inactive_user_attempt", user_id=user_id)
            raise HTTPException(
                status_code=403,
                detail="Account is disabled",
                headers={"WWW-Authenticate": "Bearer"},
            )

        if session_id:
            async with db_service.get_session_maker() as db_session:
                auth_session = await db_session.get(UserAuthSession, UUID(session_id))
                if not auth_session or auth_session.is_revoked:
                    logger.warning("revoked_session_attempt", session_id=session_id)
                    raise HTTPException(
                        status_code=401,
                        detail="Session has been revoked",
                        headers={"WWW-Authenticate": "Bearer"},
                    )

                auth_session.last_active_at = datetime.now(timezone.utc)
                db_session.add(auth_session)
                await db_session.commit()

            await ensure_active_session(
                session_id,
                settings.async_tasks.active_session_ttl_seconds,
                ACTIVE_SESSION_REFRESH_THRESHOLD,
            )

        return user
    except ValueError as ve:
        logger.error("token_validation_failed", error=str(ve), exc_info=True)
        raise HTTPException(
            status_code=422,
            detail="Invalid token or UUID format",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def get_auth_session_id(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(HTTPBearer(auto_error=False)),
) -> Optional[str]:
    """Extract UserAuthSession ID (sid claim) from Bearer token. Never raises."""
    if not credentials:
        return None
    try:
        token = sanitize_string(credentials.credentials)
        _user_id, session_id = verify_token(token)
        return session_id
    except Exception:
        return None


@router.post("/logout", status_code=204)
async def logout(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(security),
):
    """Explicitly revoke the current authentication session."""
    token = credentials.credentials
    user_id, session_id = verify_token(token)

    if session_id:
        async with db_service.get_session_maker() as db_session:
            auth_session = await db_session.get(UserAuthSession, UUID(session_id))
            if auth_session:
                auth_session.is_revoked = True
                auth_session.last_active_at = datetime.now(timezone.utc)
                db_session.add(auth_session)
                await db_session.commit()
                logger.info(f"session_revoked: {session_id} for user {user_id}")

        await remove_active_session(session_id)

    return Response(status_code=204)


@router.post("/register", response_model=AuthResponse)
@limiter.limit(get_dynamic_auth_limit)
async def register_user(request: Request, user_data: UserCreate):
    """Register a new user."""
    try:
        sanitized_email = sanitize_email(user_data.email)
        password = user_data.password.get_secret_value()
        validate_password_strength(password)

        if not user_data.otp:
            raise HTTPException(status_code=400, detail="OTP is required for registration")

        is_valid = await otp_service.verify_otp(sanitized_email, user_data.otp, purpose="register")
        if not is_valid:
            raise HTTPException(status_code=400, detail="Invalid or expired OTP")
    except ValueError as ve:
        logger.error("user_registration_validation_failed", error=str(ve), exc_info=True)
        raise HTTPException(status_code=422, detail=str(ve))

    existing_user = await db_service.get_user_by_email(sanitized_email)
    if existing_user:
        if existing_user.google_id and not existing_user.hashed_password:
            raise HTTPException(
                status_code=400,
                detail="This email is already linked to a Google account. Please log in using Google."
            )
        raise HTTPException(status_code=400, detail="Email already registered. Please log in.")

    # 🛑 INVITE ONLY CHECK
    from app.services.invite_code_service import invite_code_service
    if not user_data.invite_code:
        raise HTTPException(
            status_code=403, 
            detail="GriidAi is currently invite-only. Please use the unique link provided in your invitation."
        )
    
    invite = await invite_code_service.validate_code(user_data.invite_code)
    if not invite:
        raise HTTPException(
            status_code=403, 
            detail="Invalid or already used invite code. Please contact support if you believe this is an error."
        )

    new_ref_code = await referral_service.generate_unique_referral_code()
    async with db_service.get_session_maker() as db_session:
        user = User(
            email=sanitized_email,
            hashed_password=await User.hash_password(password),
            first_name=user_data.first_name,
            last_name=user_data.last_name,
            referral_code=new_ref_code,
            current_credit_balance=0.0,
        )
        db_session.add(user)
        await db_session.flush()
        await db_session.refresh(user)

        # Consume the invite in the same transaction so user creation and invite usage stay in sync.
        invite_consumed = await invite_code_service.mark_code_as_used(user_data.invite_code, user.id, session=db_session)
        if not invite_consumed:
            raise HTTPException(
                status_code=409,
                detail="Invite code was already used. Please request a new invitation link."
            )

        await db_session.commit()

    # Referral feature is temporarily disabled (1-2 weeks)
    """
    if user_data.referral_code:
        client_ip = request.client.host if request.client else "127.0.0.1"
        user_agent = request.headers.get("user-agent")
        async with db_service.get_session_maker() as db_session:
            await referral_service.create_referral_attribution(
                user.id, user_data.referral_code, signup_ip=client_ip, device_fingerprint=user_agent, session=db_session
            )
            await db_session.commit()
    """

    user_roles = await db_service.get_user_roles(user.id)

    session_id = str(uuid.uuid4())
    refresh_expiry = datetime.now(timezone.utc) + timedelta(days=settings.auth.jwt_refresh_token_expire_days)

    auth_session = UserAuthSession(
        id=UUID(session_id),
        user_id=user.id,
        details=build_session_details(request),
        expires_at=refresh_expiry,
    )

    async with db_service.get_session_maker() as db_session:
        db_session.add(auth_session)
        await db_session.commit()

    access_token = create_access_token(str(user.id), auth_session_id=session_id)
    refresh_token = create_refresh_token(str(user.id), auth_session_id=session_id)

    token_pair = TokenPair(
        access_token=access_token.access_token,
        refresh_token=refresh_token.access_token,
        token_type="bearer",
        expires_at=access_token.expires_at,
        refresh_expires_at=refresh_token.expires_at,
    )

    return AuthResponse(
        user=UserResponse(
            id=user.id,
            email=user.email,
            first_name=user.first_name,
            last_name=user.last_name,
            profile_picture=user.profile_picture,
            roles=user_roles,
            referral_code=user.referral_code,
            current_credit_balance=float(user.current_credit_balance),
        ),
        tokens=token_pair,
    )


@router.post("/login", response_model=AuthResponse)
@limiter.limit(get_dynamic_auth_limit)
async def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    grant_type: str = Form(default="password"),
    revoke_session_id: Optional[str] = Form(None),
):
    """Login a user."""
    try:
        sanitized_email = sanitize_email(username)
        grant_type = sanitize_string(grant_type)
        if revoke_session_id:
            revoke_session_id = sanitize_string(revoke_session_id)
    except ValueError as ve:
        logger.error("login_validation_failed", error=str(ve), exc_info=True)
        raise HTTPException(status_code=422, detail=str(ve))

    if grant_type != "password":
        raise HTTPException(status_code=400, detail="Unsupported grant type. Must be 'password'")

    redis = get_redis_client(async_mode=True)
    lock_key = f"auth:lock:{sanitized_email}"
    is_locked = await redis.get(lock_key)
    if is_locked:
        raise HTTPException(
            status_code=403,
            detail=f"Account is temporarily locked. Try again in {settings.auth.auth_lockout_duration_minutes} minutes.",
        )

    user = await db_service.get_user_by_email(sanitized_email)

    if user and user.hashed_password is None and user.google_id:
        raise HTTPException(
            status_code=400,
            detail="This account is linked to Google. Please use 'Sign in with Google' to continue.",
        )

    if not user or not await user.verify_password(password):
        fail_key = f"auth:fails:{sanitized_email}"
        fails = await redis.incr(fail_key)
        if fails == 1:
            await redis.expire(fail_key, 3600)

        if fails >= settings.auth.auth_max_failed_attempts:
            await redis.set(lock_key, "1", ex=settings.auth.auth_lockout_duration_minutes * 60)
            await redis.delete(fail_key)
            raise HTTPException(
                status_code=403,
                detail=f"Too many failed attempts. Account locked for {settings.auth.auth_lockout_duration_minutes} minutes.",
            )

        raise HTTPException(
            status_code=401,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.is_active:
        raise HTTPException(
            status_code=403,
            detail="Account is disabled",
            headers={"WWW-Authenticate": "Bearer"},
        )

    await redis.delete(f"auth:fails:{sanitized_email}")

    from app.services.session_service import session_service
    from app.utils.geo_ip import resolve_ip_location

    client_ip = request.client.host if request.client else "127.0.0.1"
    location_data = await resolve_ip_location(client_ip)

    if revoke_session_id:
        await session_service.revoke_session(revoke_session_id, user.id)

    await session_service.validate_session_constraints(
        user_id=user.id,
        new_location=location_data
    )

    user_roles = await db_service.get_user_roles(user.id)

    session_id = str(uuid.uuid4())
    refresh_expiry = datetime.now(timezone.utc) + timedelta(days=settings.auth.jwt_refresh_token_expire_days)

    auth_session = UserAuthSession(
        id=UUID(session_id),
        user_id=user.id,
        details=build_session_details(request, location_data),
        expires_at=refresh_expiry,
    )

    async with db_service.get_session_maker() as db_session:
        db_session.add(auth_session)
        await db_session.commit()

    access_token = create_access_token(str(user.id), auth_session_id=session_id)
    refresh_token = create_refresh_token(str(user.id), auth_session_id=session_id)

    token_pair = TokenPair(
        access_token=access_token.access_token,
        refresh_token=refresh_token.access_token,
        token_type="bearer",
        expires_at=access_token.expires_at,
        refresh_expires_at=refresh_token.expires_at,
    )

    return AuthResponse(
        user=UserResponse(
            id=user.id,
            email=user.email,
            first_name=user.first_name,
            last_name=user.last_name,
            profile_picture=user.profile_picture,
            roles=user_roles,
            referral_code=user.referral_code,
            current_credit_balance=float(user.current_credit_balance),
        ),
        tokens=token_pair,
    )


@router.post("/refresh", response_model=TokenPair)
@limiter.limit(get_dynamic_auth_limit)
async def refresh_token(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(security),
):
    """Refresh user tokens."""
    try:
        token = sanitize_string(credentials.credentials)
        user_id, session_id = verify_refresh_token(token)
    except ValueError as ve:
        logger.error("refresh_token_failed", error=str(ve), exc_info=True)
        raise HTTPException(status_code=422, detail=str(ve))

    if not user_id:
        raise HTTPException(
            status_code=401,
            detail="Invalid refresh token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        user_uuid = UUID(user_id)
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid refresh token subject")

    user = await db_service.get_user(user_uuid)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if not user.is_active:
        raise HTTPException(status_code=403, detail="Account is disabled")

    if session_id:
        async with db_service.get_session_maker() as db_session:
            auth_session = await db_session.get(UserAuthSession, UUID(session_id))
            if not auth_session or auth_session.is_revoked:
                raise HTTPException(status_code=401, detail="Session has been revoked")

        await ensure_active_session(
            session_id,
            settings.async_tasks.active_session_ttl_seconds,
            ACTIVE_SESSION_REFRESH_THRESHOLD,
        )

    access_token = create_access_token(str(user.id), auth_session_id=session_id)
    refresh_token = create_refresh_token(str(user.id), auth_session_id=session_id)

    return TokenPair(
        access_token=access_token.access_token,
        refresh_token=refresh_token.access_token,
        token_type="bearer",
        expires_at=access_token.expires_at,
        refresh_expires_at=refresh_token.expires_at,
    )


@router.get("/me", response_model=UserResponse)
async def get_me(user: User = Depends(get_current_user)):
    """Get current authenticated user with roles."""
    user_roles = await db_service.get_user_roles(user.id)
    return UserResponse(
        id=user.id,
        email=user.email,
        first_name=user.first_name,
        last_name=user.last_name,
        profile_picture=user.profile_picture,
        roles=user_roles,
        referral_code=user.referral_code,
        current_credit_balance=float(user.current_credit_balance),
    )


@router.post("/forgot-password", response_model=ForgotPasswordResponse)
@limiter.limit(get_dynamic_auth_limit)
async def forgot_password(
    request: Request,
    payload: ForgotPasswordRequest,
):
    """Handle forgot password requests."""
    sanitized_email = sanitize_email(payload.email)
    user = await db_service.get_user_by_email(sanitized_email)

    generic_message = {"message": "If an account exists with this email, a password reset email has been sent."}
    if not user:
        return generic_message

    reset_token_obj = create_password_reset_token(str(user.id))
    reset_token = reset_token_obj.access_token
    reset_link = f"{settings.app.frontend_url}/reset-password?token={reset_token}"

    token_hash = hash_token(reset_token)
    await db_service.create_password_reset_token(
        user_id=user.id,
        token_hash=token_hash,
        expires_at=reset_token_obj.expires_at,
    )

    rendered = render_email(
        "password_reset",
        {
            "first_name": user.first_name or "",
            "reset_link": reset_link,
            "project_name": settings.app.project_name or "Support",
        },
    )

    send_email_task.delay(
        sanitized_email,
        "Password Reset Request",
        rendered["html"],
        rendered["text"],
    )

    return generic_message


@router.post("/reset-password", response_model=ResetPasswordResponse)
@limiter.limit(get_dynamic_auth_limit)
async def reset_password(request: Request, payload: ResetPasswordRequest):
    """Complete the password reset process."""
    try:
        token = sanitize_string(payload.token)
        new_password = payload.new_password.get_secret_value()
        validate_password_strength(new_password)
    except ValueError as ve:
        logger.error("reset_password_validation_failed", error=str(ve), exc_info=True)
        raise HTTPException(status_code=422, detail=str(ve))

    token_hash = hash_token(token)
    reset_token_data = await db_service.get_password_reset_token(token_hash)

    if not reset_token_data:
        raise HTTPException(status_code=401, detail="Invalid token")

    if reset_token_data.used_at:
        raise HTTPException(status_code=401, detail="Token has already been used")

    from datetime import UTC

    if reset_token_data.expires_at < datetime.now(UTC):
        raise HTTPException(status_code=401, detail="Token has expired")

    user = await db_service.get_user(reset_token_data.user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    hashed_password = await User.hash_password(new_password)
    await db_service.reset_password_with_token(user.id, hashed_password, token_hash)

    return {"message": "Password reset successful."}


@router.post("/otp/request", status_code=202)
@limiter.limit(get_dynamic_auth_limit)
async def request_otp(request: Request, otp_req: OTPRequest):
    """Request an OTP."""
    email = sanitize_email(otp_req.email)
    purpose = otp_req.purpose

    if purpose == "register":
        # 🛑 INVITE ONLY CHECK (Pre-validation)
        from app.services.invite_code_service import invite_code_service
        if not otp_req.invite_code:
            raise HTTPException(
                status_code=403, 
                detail="Invite code is required to register."
            )
        
        invite = await invite_code_service.validate_code(otp_req.invite_code)
        if not invite:
            raise HTTPException(
                status_code=403, 
                detail="Invalid or already used invite code."
            )

    # Check cooldown
    cooldown = await otp_service.get_cooldown(email, purpose)
    if cooldown > 0:
        raise HTTPException(
            status_code=429,
            detail=f"Please wait {cooldown} seconds before requesting another code."
        )

    user = await db_service.get_user_by_email(email)

    if purpose == "register":
        if user:
            if user.google_id and not user.hashed_password:
                raise HTTPException(
                    status_code=400,
                    detail="This email is already linked to a Google account. Please log in using Google."
                )
            raise HTTPException(status_code=400, detail="Email already registered. Please log in.")
    elif purpose == "login":
        if not user:
            raise HTTPException(status_code=404, detail="Account not found. Please register first.")

        if user.google_id and not user.hashed_password:
            raise HTTPException(
                status_code=400,
                detail="This account is linked to Google. Please use 'Sign in with Google' to continue."
            )

    otp = otp_service.generate_otp()
    await otp_service.save_otp(email, otp, purpose)

    email_data = render_email("otp_login", {"otp_code": otp})
    send_email_task.delay(email, "Your GriidAi Login Code", email_data["html"], email_data["text"])

    return {"message": "OTP sent successfully"}
