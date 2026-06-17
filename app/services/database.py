"""This file contains the database service for the application."""
from __future__ import annotations

import secrets
from typing import (
    List,
    Optional,
    Any,
)
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine, AsyncSession
from sqlalchemy.engine.url import make_url
from sqlalchemy import select, desc, or_, text
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.logging import logger
from app.models.base import Base
from app.models.session import Session as ChatSession
from app.models.user import User
from app.models.task import Task, TaskExecutor
from app.models.tool import Tool
from app.models.password_reset_token import PasswordResetToken
from app.models.role import Role
from app.models.user_role import UserRole
from app.models.visualization import MapConfig
from app.models.files import Asset, AssetStatus
from datetime import datetime, timezone
from uuid import UUID


class DatabaseService:
    """Service class for database operations.

    Industrial Upgrade: Maintains a cache of engines indexed by the event loop
    to prevent 'attached to a different loop' errors in worker threads
    without exhausting connection pools.
    """

    def __init__(self):
        """Initialize database service."""
        self._engine_cache = {}
        self._session_maker_cache = {}

    def _get_loop_id(self) -> int:
        """Get a unique identifier for the current event loop."""
        import asyncio
        try:
            return id(asyncio.get_event_loop())
        except RuntimeError:
            # If no loop exists, we're in a pure sync context (rare)
            return 0
    
    async def get_all_users(self):
        async with self.session_maker() as session:
            result = await session.execute(
                select(User).where(User.deleted_at.is_(None))
              )
            return result.scalars().all()

    def _init_engine_for_loop(self):
        """Initialize engine and session maker for the current loop if not exists."""
        loop_id = self._get_loop_id()

        if loop_id in self._engine_cache:
            return

        try:
            if not settings.database.postgres_url:
                raise ValueError("POSTGRES_URL is not set in settings")

            pool_size = settings.database.postgres_pool_size
            max_overflow = settings.database.postgres_max_overflow

            # Reduce pool size for background workers to prevent connection exhaustion
            try:
                # If we aren't in the main thread, we are likely a worker
                import threading
                if threading.current_thread() != threading.main_thread():
                    pool_size = max(2, pool_size // 4)
                    max_overflow = 2
            except Exception:
                pass

            async_url = self._to_async_url(settings.database.postgres_url)
            
            # Use centralized robust JSON serializer
            from app.utils.serialization import json_dumps

            engine = create_async_engine(
                async_url,
                pool_pre_ping=True,
                pool_size=pool_size,
                max_overflow=max_overflow,
                pool_timeout=30,
                pool_recycle=1800,
                json_serializer=json_dumps
            )

            self._engine_cache[loop_id] = engine
            self._session_maker_cache[loop_id] = async_sessionmaker(
                engine, expire_on_commit=False, class_=AsyncSession
            )

            logger.info(
                "database_engine_created",
                loop_id=loop_id,
                pool_size=pool_size,
                is_worker=threading.current_thread() != threading.main_thread()
            )
        except Exception as e:
            logger.error("database_initialization_error", error=str(e))
            if not settings.is_production_like:
                raise

    def _to_async_url(self, url: str) -> str:
        """Convert a database URL to its asynchronous counterpart."""
        if not url:
            return url
        parsed = make_url(url)
        driver = parsed.drivername
        if driver.startswith("postgresql") and "+asyncpg" not in driver:
            driver = "postgresql+asyncpg"
        elif driver.startswith("sqlite") and "+aiosqlite" not in driver:
            driver = "sqlite+aiosqlite"
        return parsed.set(drivername=driver).render_as_string(hide_password=False)

    @property
    def engine(self):
        """Get the database engine for the current loop."""
        self._init_engine_for_loop()
        return self._engine_cache[self._get_loop_id()]

    @property
    def session_maker(self):
        """Get the session maker for the current loop."""
        self._init_engine_for_loop()
        return self._session_maker_cache[self._get_loop_id()]

    def get_session_maker(self):
        """Get a session instance for creating database sessions."""
        return self.session_maker()

    async def _create_tables(self) -> None:
        """Create all tables in the database."""
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    async def create_user(
        self, 
        email: str, 
        password: str, 
        first_name: str, 
        last_name: Optional[str] = None,
        referral_code: str = None
    ) -> User:
        """Create a new user.

        Args:
            email: User's email address
            password: Hashed password
            first_name: User's first name
            last_name: Optional last name
            referral_code: Unique referral code for the user

        Returns:
            User: The created user
        """
        async with self.session_maker() as session:
            user = User(
                email=email, 
                hashed_password=password, 
                first_name=first_name, 
                last_name=last_name,
                referral_code=referral_code,
                current_credit_balance=0.0
            )
            session.add(user)
            await session.commit()
            await session.refresh(user)
            logger.info("user_created", email=email, referral_code=referral_code)
            return user

    async def get_user(self, user_id: UUID) -> Optional[User]:
        """Get a user by ID."""
        async with self.session_maker() as session:
            statement = select(User).where(User.id == user_id, User.deleted_at.is_(None))
            result = await session.execute(statement)
            return result.scalars().first()

    async def get_user_by_email(self, email: str) -> Optional[User]:
        """Get a user by email.

        Args:
            email: The email of the user to retrieve

        Returns:
            Optional[User]: The user if found, None otherwise
        """
        async with self.session_maker() as session:
            statement = select(User).where(User.email == email, User.deleted_at.is_(None))
            result = await session.execute(statement)
            return result.scalars().first()

    async def create_session(self, session_id: str, user_id: UUID, name: str = "") -> ChatSession:
        """Create a new chat session.

        Args:
            session_id: The ID for the new session
            user_id: The ID of the user who owns the session
            name: Optional name for the session (defaults to empty string)

        Returns:
            ChatSession: The created session
        """
        async with self.session_maker() as session:
            chat_session = ChatSession(id=session_id, user_id=user_id, name=name)
            session.add(chat_session)
            await session.commit()
            await session.refresh(chat_session)
            logger.info("session_created", session_id=session_id, user_id=user_id, name=name)
            return chat_session

    async def get_session(self, session_id: str) -> Optional[ChatSession]:
        """Get a session by ID."""
        async with self.session_maker() as session:
            statement = select(ChatSession).where(ChatSession.id == session_id, ChatSession.deleted_at.is_(None))
            result = await session.execute(statement)
            return result.scalars().first()

    async def get_user_sessions(self, user_id: UUID) -> List[ChatSession]:
        """Get all sessions for a user.

        Args:
            user_id: The ID of the user

        Returns:
            List[ChatSession]: List of user's sessions
        """
        async with self.session_maker() as session:
            statement = (
                select(ChatSession)
                .where(ChatSession.user_id == user_id, ChatSession.deleted_at.is_(None))
                .order_by(desc(ChatSession.created_at))
            )
            result = await session.execute(statement)
            return list(result.scalars().all())

    async def update_session_name(self, session_id: str, name: str) -> ChatSession:
        """Update a session's name.

        Args:
            session_id: The ID of the session to update
            name: The new name for the session

        Returns:
            ChatSession: The updated session

        Raises:
            HTTPException: If session is not found
        """
        async with self.session_maker() as session:
            chat_session = await session.get(ChatSession, session_id)
            if not chat_session:
                raise HTTPException(status_code=404, detail="Session not found")

            chat_session.name = name
            session.add(chat_session)
            await session.commit()
            await session.refresh(chat_session)
            logger.info("session_name_updated", session_id=session_id, name=name)
            return chat_session

    # --- Task Methods ---
    async def create_task(
        self,
        external_id: str,
        name: str,
        session_id: str,
        description: str = None,
        result: dict = None,
        details: dict = None,
        toolcall_id: str = None,
        executor: str = TaskExecutor.CLOUD_RUN.value,
        progress_message: str = None,
        progress_percent: float = None,
        trace_id: str = None,
        job_id: int = None,
        parent_id: UUID = None,
        escalated_from_id: UUID = None,
        tool_type: str = "tool",
    ) -> Task:
        """Create a new task and associate it with a session.

        Args:
            external_id: Executor-specific task ID (Celery/Cloud Run/Modal)
            name: Name/identifier of the task/tool
            session_id: Session ID the task belongs to
            description: Short description of the task
            result: Optional initial result object (can be empty dict)
            details: Optional metadata/details for the task
            toolcall_id: Optional identifier linking this task to a specific tool invocation
            executor: Execution backend identifier
            progress_message: Optional latest progress message
            progress_percent: Optional latest progress percent
            trace_id: Request trace ID for log correlation
            job_id: ID of the execution template used
            parent_id: ID of the parent task if this is a sub-task
            escalated_from_id: ID of the previous failed task that was escalated to this one
            tool_type: The type of tool (tool or workflow)

        Returns:
            Task: The created Task object
        """
        async with self.session_maker() as session:
            task = Task(
                external_id=external_id,
                executor=executor,
                name=name,
                session_id=session_id,
                description=description,
                result=result,
                details=details,
                toolcall_id=toolcall_id,
                progress_message=progress_message,
                progress_percent=progress_percent,
                parent_id=parent_id,
                escalated_from_id=escalated_from_id,
                trace_id=trace_id,
                job_id=job_id,
                tool_type=tool_type,
            )
            session.add(task)
            await session.commit()
            await session.refresh(task)
            logger.info(
                "task_created",
                task_id=task.id,
                external_id=external_id,
                name=name,
                session_id=session_id,
                description=description,
                result=result,
                details=details,
                toolcall_id=toolcall_id,
                executor=executor,
                trace_id=trace_id,
                job_id=job_id,
            )
            return task

    async def update_task(
        self,
        task_id: UUID,
        status: str = None,
        result: dict = None,
        details: dict = None,
        description: str = None,
        progress_message: str = None,
        progress_percent: float = None,
        external_id: str = None,
    ) -> Task:
        """Update an existing task with new information.

        Args:
            task_id: Internal task ID
            status: Optional new status (e.g., SUCCESS, FAILURE)
            result: Optional updated result dictionary
            details: Optional updated metadata/details dictionary
            description: Optional updated description
            progress_message: Optional latest progress message
            progress_percent: Optional latest progress percent
            external_id: Optional updated executor-specific ID

        Returns:
            Task: The updated Task object
        """
        async with self.session_maker() as session:
            task = await session.get(Task, task_id)
            if not task:
                raise ValueError(f"Task with id {task_id} not found")

            if status is not None:
                task.status = status
            if result is not None:
                task.result = result
            if details is not None:
                task.details = details
            if description is not None:
                task.description = description
            if progress_message is not None:
                task.progress_message = progress_message
            if progress_percent is not None:
                task.progress_percent = progress_percent
            if external_id is not None:
                task.external_id = external_id

            task.updated_at = datetime.now(timezone.utc)

            session.add(task)
            await session.commit()
            await session.refresh(task)

            logger.info(
                "task_updated",
                task_id=task_id,
                status=status,
                result=result,
                details=details,
                description=description,
                progress_message=progress_message,
                progress_percent=progress_percent,
            )
            return task

    async def get_task(self, task_id: UUID) -> Optional[Task]:
        """Get a task by internal ID."""
        async with self.session_maker() as session:
            return await session.get(Task, task_id)

    async def get_task_by_external_id(self, external_id: str) -> Optional[Task]:
        """Get a task by executor-specific ID."""
        async with self.session_maker() as session:
            statement = select(Task).where(Task.external_id == external_id)
            result = await session.execute(statement)
            return result.scalars().first()

    async def get_session_tasks(
        self,
        session_id: Optional[str] = None,
        states: Optional[List[str]] = None,
        names: Optional[List[str]] = None,
        is_toolcall: Optional[bool] = None,
    ) -> List[Task]:
        """Get tasks, optionally filtered by session, states, and names, ordered by creation time."""
        async with self.session_maker() as session:
            statement = select(Task)

            if session_id is not None:
                statement = statement.where(Task.session_id == session_id)

            if states:
                statement = statement.where(Task.status.in_(states))

            if names:
                statement = statement.where(Task.name.in_(names))

            if is_toolcall is True:
                statement = statement.where(or_(Task.toolcall_id.isnot(None), Task.parent_id.isnot(None)))
            elif is_toolcall is False:
                statement = statement.where(Task.toolcall_id.is_(None)).where(Task.parent_id.is_(None))

            statement = statement.order_by(desc(Task.created_at))
            result = await session.execute(statement)
            return list(result.scalars().all())

    # --- Asset Methods ---
    async def get_asset(self, asset_id: str | UUID) -> Optional[Any]:
        """Get an asset by ID (str or UUID) with its files eagerly loaded."""
        async with self.session_maker() as session:
            stmt = select(Asset).where(Asset.id == asset_id, Asset.deleted_at.is_(None)).options(selectinload(Asset.files))
            result = await session.execute(stmt)
            return result.scalars().first()

    async def create_asset(
        self,
        id: str,
        session_id: str,
        name: str,
        kind: str,
        status: str,
        metadata: dict = None,
        source: str = "user_upload",
        created_by_task_id: UUID = None,
    ) -> Any:
        """Create a new asset record."""
        async with self.session_maker() as session:
            # Resolve user_id from session
            chat_session = await session.get(ChatSession, session_id)
            if not chat_session:
                raise ValueError(f"Session {session_id} not found")

            user_id = chat_session.user_id

            from app.services.assets.semantics import normalize_asset_metadata
            asset = Asset(
                id=id,
                session_id=session_id,
                user_id=user_id,
                name=name,
                kind=kind,
                status=status,
                metadata_=normalize_asset_metadata(metadata),
                source=source,
                created_by_task_id=created_by_task_id,
            )
            session.add(asset)
            await session.commit()
            await session.refresh(asset)

            # 🚀 Unified Status & Cache Handoff
            from app.services.assets.service import asset_service
            await asset_service.update_status(asset.id, AssetStatus(status), session)

            return asset

    async def update_asset(self, asset_id: str, updates: dict) -> Any:
        """Update arbitrary fields on an asset record."""
        async with self.session_maker() as session:
            stmt = select(Asset).where(Asset.id == asset_id, Asset.deleted_at.is_(None))
            res = await session.execute(stmt)
            asset = res.scalars().first()
            if not asset:
                raise ValueError(f"Asset {asset_id} not found")
            
            # 🚀 Unified Status & Cache Handoff
            if "status" in updates:
                from app.services.assets.service import asset_service
                status_val = updates.pop("status")
                # Extract metadata if present so update_status can handle it atomically
                meta_val = updates.pop("metadata_", None)
                await asset_service.update_status(asset.id, AssetStatus(status_val), session, metadata=meta_val)
            
            if "metadata_" in updates:
                from app.services.gis.vector.metadata import merge_asset_metadata
                asset.metadata_ = merge_asset_metadata(asset.metadata_, updates["metadata_"] or {}, kind=asset.kind)

            for key, value in updates.items():
                if key == "metadata_":
                    continue
                setattr(asset, key, value)
            asset.updated_at = datetime.now(timezone.utc)
            await session.commit()

    async def resolve_asset_sql_for_tool(self, asset_id: str, session_id: str) -> dict:
        """Resolve an asset to SQL + minimal flat data needed by tools."""
        from app.services.duckdb_service import duckdb_service

        read_func, _phys_id, physical_asset, target_asset = await duckdb_service.resolve_asset_sql(asset_id, session_id)
        target_meta = dict(target_asset.metadata_ or {})
        target_meta.update(
            {
                "root_asset_id": str(target_asset.root_asset_id) if target_asset.root_asset_id else None,
                "parent_asset_id": str(target_asset.parent_asset_id) if target_asset.parent_asset_id else None,
                "container_asset_id": str(target_asset.container_asset_id) if target_asset.container_asset_id else None,
                "asset_role": target_asset.asset_role,
            }
        )
        return {
            "read_func": read_func,
            "physical_id": str(physical_asset.id),
            "kind": physical_asset.kind,
            "status": physical_asset.status,
            "physical_metadata": physical_asset.metadata_ or {},
            "target_metadata": target_meta,
            "files": [
                {
                    "file_format": f.file_format,
                    "status": f.status,
                    "storage_path": f.storage_path,
                    "deleted_at": f.deleted_at.isoformat() if f.deleted_at else None,
                    "metadata_": f.metadata_ or {},
                }
                for f in (physical_asset.files or [])
            ],
        }

    async def get_session_asset_runtime_record(self, session_id: str, handle: str) -> Optional[dict[str, Any]]:
        """Resolve a session-local asset handle to the minimal worker runtime record."""
        from app.services.assets.service import get_session_asset_runtime_record

        return await get_session_asset_runtime_record(session_id, handle)

    async def reset_password_with_token(self, user_id: UUID, new_hashed_password: str, token_hash: str) -> None:
        """Atomically update password and invalidate reset tokens.

        1. Update user password.
        2. Mark current token as used.
        3. Invalidate all other unused tokens for this user.
        """
        async with self.session_maker() as session:
            user = await session.get(User, user_id)
            if not user:
                raise HTTPException(status_code=404, detail="User not found")
            user.hashed_password = new_hashed_password
            session.add(user)

            statement = select(PasswordResetToken).where(PasswordResetToken.token_hash == token_hash)
            result = await session.execute(statement)
            current_token = result.scalars().first()
            now = datetime.now(timezone.utc)

            if current_token:
                current_token.used_at = now
                session.add(current_token)

            stmt = select(PasswordResetToken).where(
                PasswordResetToken.user_id == user_id, PasswordResetToken.used_at.is_(None)
            )
            unused_result = await session.execute(stmt)
            unused_tokens = unused_result.scalars().all()

            for token in unused_tokens:
                token.used_at = now
                session.add(token)

            await session.commit()
            logger.info("password_reset_atomic_success", user_id=user_id)

    async def health_check(self) -> bool:
        """Check database connection health.

        Returns:
            bool: True if database is healthy, False otherwise
        """
        try:
            async with self.session_maker() as session:
                await session.execute(text("SELECT 1"))
            return True
        except Exception as e:
            logger.error("database_health_check_failed", error=str(e))
            return False

    async def dispose(self) -> None:
        """Dispose of the database engine."""
        await self.engine.dispose()

    async def create_password_reset_token(
        self, user_id: UUID, token_hash: str, expires_at: datetime
    ) -> "PasswordResetToken":
        """Create a new password reset token."""
        async with self.session_maker() as session:
            reset_token = PasswordResetToken(user_id=user_id, token_hash=token_hash, expires_at=expires_at)
            session.add(reset_token)
            await session.commit()
            await session.refresh(reset_token)
            logger.info("password_reset_token_created_in_db", user_id=user_id)
            return reset_token

    async def get_password_reset_token(self, token_hash: str) -> Optional["PasswordResetToken"]:
        """Get a password reset token by its hash."""
        async with self.session_maker() as session:
            statement = select(PasswordResetToken).where(PasswordResetToken.token_hash == token_hash)
            result = await session.execute(statement)
            return result.scalars().first()

    async def get_role_by_name(self, role_name: str) -> Optional[Role]:
        """Get a role by its name.

        Args:
            role_name: The name of the role (e.g., 'admin', 'super_admin')

        Returns:
            Optional[Role]: The role if found, None otherwise
        """
        async with self.session_maker() as session:
            statement = select(Role).where(Role.name == role_name)
            result = await session.execute(statement)
            return result.scalars().first()

    async def create_role(self, role_name: str) -> Role:
        """Create a role if it doesn't exist.

        Args:
            role_name: The name of the role

        Returns:
            Role: The created or existing role
        """
        async with self.session_maker() as session:
            statement = select(Role).where(Role.name == role_name)
            result = await session.execute(statement)
            role = result.scalars().first()
            if role:
                return role

            role = Role(name=role_name)
            session.add(role)
            await session.commit()
            await session.refresh(role)
            logger.info("role_created", role_name=role_name)
            return role

    async def get_user_roles(self, user_id: UUID) -> List[str]:
        """Get all role names for a user.

        Args:
            user_id: The user ID

        Returns:
            List[str]: List of role names
        """
        async with self.session_maker() as session:
            statement = (
                select(Role.name)
                .join(UserRole, Role.id == UserRole.role_id)
                .where(UserRole.user_id == user_id)
            )
            result = await session.execute(statement)
            return list(result.scalars().all())

    async def assign_role(self, user_id: UUID, role_name: str) -> bool:
        """Assign a role to a user.

        Args:
            user_id: The user ID
            role_name: The name of the role to assign

        Returns:
            bool: True if successful, False otherwise
        """
        async with self.session_maker() as session:
            role = await self.get_role_by_name(role_name)
            if not role:
                logger.error("role_not_found", role_name=role_name)
                return False

            statement = select(UserRole).where(
                UserRole.user_id == user_id,
                UserRole.role_id == role.id
            )
            result = await session.execute(statement)
            existing = result.scalars().first()

            if existing:
                logger.info("role_already_assigned", user_id=user_id, role_name=role_name)
                return True

            user_role = UserRole(user_id=user_id, role_id=role.id)
            session.add(user_role)
            await session.commit()
            logger.info("role_assigned", user_id=user_id, role_name=role_name)
            return True

    async def remove_role(self, user_id: UUID, role_name: str) -> bool:
        """Remove a role from a user.

        Args:
            user_id: The user ID
            role_name: The name of the role to remove

        Returns:
            bool: True if successful, False otherwise
        """
        async with self.session_maker() as session:
            role = await self.get_role_by_name(role_name)
            if not role:
                logger.error("role_not_found", role_name=role_name)
                return False

            statement = select(UserRole).where(
                UserRole.user_id == user_id,
                UserRole.role_id == role.id
            )
            result = await session.execute(statement)
            user_role = result.scalars().first()

            if not user_role:
                logger.info("role_not_assigned", user_id=user_id, role_name=role_name)
                return True

            await session.delete(user_role)
            await session.commit()
            logger.info("role_removed", user_id=user_id, role_name=role_name)
            return True

    async def create_superadmin(
        self,
        email: str,
        password: str,
        first_name: str,
        last_name: Optional[str] = None
    ) -> User:
        """Create a super admin user.

        Args:
            email: Admin email
            password: Hashed password
            first_name: First name
            last_name: Optional last name

        Returns:
            User: The created super admin user
        """
        referral_code = await self._generate_unique_referral_code()
        user = await self.create_user(
            email,
            password,
            first_name,
            last_name,
            referral_code=referral_code,
        )
        success = await self.assign_role(user.id, "super_admin")
        if not success:
            logger.error("failed_to_assign_superadmin_role", user_id=user.id)

        logger.info("superadmin_created", user_id=user.id, email=email)
        return user

    async def _generate_unique_referral_code(self) -> str:
        """Generate a unique referral code for system-created users."""
        async with self.session_maker() as session:
            for _ in range(10):
                code = f"GRIID-{secrets.token_hex(3).upper()}"
                stmt = select(User).where(User.referral_code == code)
                result = await session.execute(stmt)
                if not result.scalar_one_or_none():
                    return code

        return f"GRIID-{secrets.token_hex(6).upper()}"

    async def get_tool_by_name(self, name: str) -> Optional[Tool]:
        """Fetch an active tool by its logical name."""
        async with self.session_maker() as session:
            stmt = select(Tool).where(Tool.name == name, Tool.is_active, Tool.deleted_at.is_(None))
            result = await session.execute(stmt)
            return result.scalars().first()

    async def create_map_config(
        self,
        id: str | UUID,
        session_id: str,
        asset_id: str,
        name: str,
        config: dict,
        description: Optional[str] = None,
    ) -> MapConfig:
        """Create a new map configuration record."""
        async with self.session_maker() as session:
            if isinstance(id, str):
                id = UUID(id)

            chat_session = await session.get(ChatSession, session_id)
            if not chat_session:
                raise ValueError(f"Session {session_id} not found")

            map_config = MapConfig(
                id=id,
                session_id=session_id,
                asset_id=asset_id,
                name=name,
                description=description,
                config=config,
            )
            session.add(map_config)
            await session.commit()
            await session.refresh(map_config)
            logger.info("map_config_created", map_id=str(map_config.id), asset_id=asset_id)
            return map_config

    async def get_map_config(self, map_id: UUID, session_id: str) -> Optional[dict]:
        """Fetch a map configuration by ID and session, returns serializable dict or None."""
        from app.models.visualization import MapConfig as MapConfigModel
        from sqlalchemy.orm import selectinload
        async with self.session_maker() as session:
            stmt = (
                select(MapConfigModel)
                .where(
                    MapConfigModel.id == map_id,
                    MapConfigModel.session_id == UUID(session_id),
                    MapConfigModel.deleted_at.is_(None),
                )
                .options(selectinload(MapConfigModel.asset))
            )
            result = await session.execute(stmt)
            obj = result.scalars().first()
            if obj is None:
                return None
            return {
                "id": str(obj.id),
                "session_id": str(obj.session_id),
                "asset_id": str(obj.asset_id),
                "name": obj.name,
                "asset_name": obj.asset.name if obj.asset else None,
                "config": dict(obj.config or {}),
            }

    async def update_map_config(self, map_id: UUID, session_id: str, config: dict, name: str | None = None) -> None:
        """Update the config JSON of a map configuration."""
        from app.models.visualization import MapConfig as MapConfigModel
        async with self.session_maker() as session:
            stmt = (
                select(MapConfigModel)
                .where(
                    MapConfigModel.id == map_id,
                    MapConfigModel.session_id == UUID(session_id),
                    MapConfigModel.deleted_at.is_(None),
                )
            )
            result = await session.execute(stmt)
            obj = result.scalars().first()
            if obj is None:
                raise ValueError(f"MapConfig {map_id} not found for session {session_id}")
            obj.config = config
            if name is not None:
                obj.name = name
            await session.commit()

    async def sync_internal_tools(self) -> None:
        """Synchronize codebase-managed tools (@internal_tool) with the database registry.
        
        This ensures that:
        1. New codebase tools are automatically registered in the DB.
        2. Descriptions and background status are updated from the source code.
        3. Stale shadow records are marked as CODEBASE but potentially inactive.
        """
        # Ensure all internal tools are imported and registered before sync.
        import app.core.agents.tools.internal  # noqa: F401
        from app.core.agents.tools.base import INTERNAL_TOOL_STORE
        from app.models.tool import Tool, ToolStatus
        import uuid

        logger.info("syncing_internal_tools", tool_count=len(INTERNAL_TOOL_STORE))
        
        async with self.session_maker() as session:
            for name, entry in INTERNAL_TOOL_STORE.items():
                spec = entry["spec"]
                stmt = select(Tool).where(Tool.name == name)
                res = await session.execute(stmt)
                existing = res.scalars().first()

                shadow_data = {
                    "display_name": spec.display_name,
                    "description": spec.description or "",
                    "type": spec.type,
                    "is_background": spec.is_background,
                    "visibility": spec.visibility,
                    "source": "codebase",
                    "status": ToolStatus.APPROVED.value,
                    "is_active": True,
                    "code": None, # Codebase tools have no DB code
                }

                if existing:
                    # Update existing record metadata from source
                    for k, v in shadow_data.items():
                        setattr(existing, k, v)
                    session.add(existing)
                else:
                    # Create new shadow record
                    new_tool = Tool(
                        id=str(uuid.uuid4()),
                        name=name,
                        **shadow_data
                    )
                    session.add(new_tool)
            
            await session.commit()
        
        logger.info("internal_tools_sync_complete")

    async def get_all_users_map(self):
        users = await self.get_all_users()
        return {
           user.id: {
              "email": user.email,
               "name": f"{user.first_name or ''} {user.last_name or ''}".strip()
         }
        for user in users
    }
# Create a singleton instance
database_service = DatabaseService()
