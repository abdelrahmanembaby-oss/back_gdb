from fastapi import APIRouter, Query, HTTPException, Depends
from sqlalchemy import select, func, or_, update, not_
from typing import Optional, List
from uuid import UUID
from datetime import datetime, timezone

from app.models.user import User
from app.models.role import Role
from app.models.auth_session import UserAuthSession
from app.constants.roles import UserRole
from app.utils.auth import require_role
from app.services.database import database_service
from app.schemas.general import PaginatedResponse
from app.schemas.admin import (
    DevUserListItem,
    UserCreateRequest,
    UserUpdateRequest,
    UserResetPasswordRequest,
    UserAuthSessionResponse,
    UserRoleUpdateRequest,
    RoleResponse
)
from app.services.active_session_tracker import remove_active_session

router = APIRouter()

@router.get("/users", response_model=PaginatedResponse[DevUserListItem])
async def list_users(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    q: Optional[str] = Query(None, description="Search by name or email"),
    user: User = Depends(require_role("super_admin")),
):
    """List users."""
    async with database_service.get_session_maker() as session:
        query = select(User).where(User.deleted_at.is_(None)).order_by(User.created_at.desc())
        filters = []

        if q:
            pattern = f"%{q.strip().lower()}%"
            filters.append(
                or_(
                    func.lower(User.email).like(pattern),
                    func.lower(User.first_name).like(pattern),
                    func.lower(User.last_name).like(pattern),
                )
            )

        if filters:
            query = query.where(*filters)

        offset = (page - 1) * page_size
        items_result = await session.execute(query.offset(offset).limit(page_size))
        items = items_result.scalars().all()

        count_stmt = select(func.count(User.id))
        if filters:
            count_stmt = count_stmt.where(*filters)
        total_result = await session.execute(count_stmt)
        total = total_result.scalar_one()

        user_ids = [item.id for item in items]

        from app.models.user_role import UserRole as UserRoleLink
        roles_stmt = (
            select(UserRoleLink.user_id, Role.name)
            .join(Role, Role.id == UserRoleLink.role_id)
            .where(UserRoleLink.user_id.in_(user_ids))
        )
        roles_rows = (await session.execute(roles_stmt)).all()
        roles_by_user: dict[UUID, list[str]] = {}
        for uid, rname in roles_rows:
            roles_by_user.setdefault(uid, []).append(rname)

        last_active_stmt = (
            select(UserAuthSession.user_id, func.max(UserAuthSession.last_active_at))
            .where(UserAuthSession.user_id.in_(user_ids))
            .group_by(UserAuthSession.user_id)
        )
        last_active_rows = (await session.execute(last_active_stmt)).all()
        last_active_by_user: dict[UUID, object] = {uid: ll for uid, ll in last_active_rows}

        items_with_roles = [
            DevUserListItem(
                id=item.id,
                email=item.email,
                first_name=item.first_name,
                last_name=item.last_name,
                is_active=item.is_active,
                created_at=item.created_at,
                last_active_at=last_active_by_user.get(item.id),
                roles=roles_by_user.get(item.id, []),
            )
            for item in items
        ]

        return {
            "items": items_with_roles,
            "total": total,
            "page": page,
            "page_size": page_size,
        }


@router.post("/users", response_model=DevUserListItem)
async def create_user(
    payload: UserCreateRequest,
    current_user: User = Depends(require_role("super_admin")),
):
    """Manually create a new user."""
    async with database_service.get_session_maker() as session:
        existing_stmt = select(User).where(User.email == payload.email)
        existing_result = await session.execute(existing_stmt)
        if existing_result.scalars().first():
            raise HTTPException(status_code=400, detail="Email already registered")

        new_user = User(
            email=payload.email,
            hashed_password=await User.hash_password(payload.password),
            first_name=payload.first_name,
            last_name=payload.last_name,
            is_active=True,
        )
        session.add(new_user)
        await session.commit()
        await session.refresh(new_user)

        for role in payload.roles:
            if role in [UserRole.ADMIN.value, UserRole.SUPER_ADMIN.value, UserRole.DEVELOPER.value]:
                await database_service.assign_role(new_user.id, role)

        roles = await database_service.get_user_roles(new_user.id)

        return DevUserListItem(
            id=new_user.id,
            email=new_user.email,
            first_name=new_user.first_name,
            last_name=new_user.last_name,
            is_active=new_user.is_active,
            created_at=new_user.created_at,
            roles=roles,
        )


@router.put("/users/{user_id}", response_model=DevUserListItem)
async def update_user(
    user_id: str,
    payload: UserUpdateRequest,
    current_user: User = Depends(require_role("super_admin")),
):
    """Update user profile details."""
    async with database_service.get_session_maker() as session:
        user_uuid = UUID(user_id)
        user = await session.get(User, user_uuid)
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        if payload.email is not None:
            email_check_stmt = select(User).where(User.email == payload.email).where(User.id != user_uuid)
            email_check = await session.execute(email_check_stmt)
            if email_check.scalars().first():
                raise HTTPException(status_code=400, detail="Email already in use")
            user.email = payload.email

        if payload.first_name is not None:
            user.first_name = payload.first_name
        if payload.last_name is not None:
            user.last_name = payload.last_name
        if payload.is_active is not None:
            if user_uuid == current_user.id and not payload.is_active:
                raise HTTPException(status_code=400, detail="Cannot disable your own account")
            user.is_active = payload.is_active

        session.add(user)
        await session.commit()
        await session.refresh(user)

        roles = await database_service.get_user_roles(user.id)

        return DevUserListItem(
            id=user.id,
            email=user.email,
            first_name=user.first_name,
            last_name=user.last_name,
            is_active=user.is_active,
            created_at=user.created_at,
            roles=roles,
        )


@router.post("/users/{user_id}/reset-password")
async def reset_user_password(
    user_id: str,
    payload: UserResetPasswordRequest,
    current_user: User = Depends(require_role("super_admin")),
):
    """Reset a user's password."""
    async with database_service.get_session_maker() as session:
        user = await session.get(User, UUID(user_id))
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        user.hashed_password = await User.hash_password(payload.password)
        session.add(user)
        await session.commit()

        return {"message": "Password reset successfully"}


@router.get("/users/{user_id}/sessions", response_model=List[UserAuthSessionResponse])
async def get_user_sessions(
    user_id: str,
    current_user: User = Depends(require_role("super_admin")),
):
    """Get all active auth sessions for a user."""
    async with database_service.get_session_maker() as session:
        user_uuid = UUID(user_id)
        user = await session.get(User, user_uuid)
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        query = select(UserAuthSession).where(
            UserAuthSession.user_id == user_uuid,
            UserAuthSession.expires_at > datetime.now(timezone.utc)
        ).order_by(UserAuthSession.last_active_at.desc())

        result = await session.execute(query)
        return result.scalars().all()


@router.delete("/users/{user_id}/sessions")
async def revoke_all_user_sessions(
    user_id: str,
    current_user: User = Depends(require_role("super_admin")),
):
    """Revoke (kill) all active auth sessions for a specific user."""
    async with database_service.get_session_maker() as session:
        user_uuid = UUID(user_id)
        # Check if user exists
        user = await session.get(User, user_uuid)
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        ids_stmt = select(UserAuthSession.id).where(
            UserAuthSession.user_id == user_uuid,
            not_(UserAuthSession.is_revoked),
            UserAuthSession.expires_at > datetime.now(timezone.utc)
        )
        ids_result = await session.execute(ids_stmt)
        session_ids = [str(sid) for sid in ids_result.scalars().all()]

        # Update all active, non-revoked sessions
        query = (
            update(UserAuthSession)
            .where(
                UserAuthSession.user_id == user_uuid,
                not_(UserAuthSession.is_revoked),
                UserAuthSession.expires_at > datetime.now(timezone.utc)
            )
            .values(is_revoked=True)
        )

        result = await session.execute(query)
        await session.commit()

        for sid in session_ids:
            await remove_active_session(sid)

        return {"message": f"Successfully revoked {result.rowcount} active sessions."}


@router.delete("/sessions/{session_id}")
async def revoke_session(
    session_id: str,
    current_user: User = Depends(require_role("super_admin")),
):
    """Revoke (kill) an auth session by ID."""
    async with database_service.get_session_maker() as session:
        auth_session = await session.get(UserAuthSession, UUID(session_id))
        if not auth_session:
            raise HTTPException(status_code=404, detail="Session not found")

        auth_session.is_revoked = True
        session.add(auth_session)
        await session.commit()

        await remove_active_session(session_id)

        return {"message": "Session revoked successfully"}


@router.post("/users/roles")
async def update_user_role(
    payload: UserRoleUpdateRequest,
    current_user: User = Depends(require_role("super_admin")),
):
    """Manage user roles."""
    if payload.action not in ["add", "remove"]:
        raise HTTPException(status_code=400, detail="Invalid action")
    async with database_service.get_session_maker() as session:
        role_stmt = select(Role).where(Role.name == payload.role)
        role_res = await session.execute(role_stmt)
        if not role_res.scalars().first():
            raise HTTPException(status_code=400, detail="Role not found")

    if payload.user_id == current_user.id:
        raise HTTPException(status_code=400, detail="Cannot self-modify")
    target_user = await database_service.get_user(payload.user_id)
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")

    if payload.action == "add":
        if await database_service.assign_role(target_user.id, payload.role):
            return {"message": "Role assigned"}
        raise HTTPException(status_code=500, detail="Failed to assign")
    else:
        if payload.role == "super_admin":
            from app.models.user_role import UserRole as UserRoleLink
            async with database_service.get_session_maker() as _cs:
                count_stmt = select(func.count(UserRoleLink.user_id)).join(Role).where(Role.name == "super_admin")
                if (await _cs.execute(count_stmt)).scalar_one() <= 1:
                    raise HTTPException(status_code=400, detail="Cannot remove last super_admin")
        if await database_service.remove_role(target_user.id, payload.role):
            return {"message": "Role removed"}
        raise HTTPException(status_code=500, detail="Failed to remove")


@router.get("/roles", response_model=List[RoleResponse])
async def get_roles(current_user: User = Depends(require_role("super_admin"))):
    async with database_service.get_session_maker() as session:
        stmt = select(Role).order_by(Role.name)
        result = await session.execute(stmt)
        return result.scalars().all()
