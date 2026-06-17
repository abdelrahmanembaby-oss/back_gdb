from pydantic import BaseModel, ConfigDict, Field, EmailStr
from datetime import datetime
from uuid import UUID
from typing import Optional, List

class DevUserListItem(BaseModel):
    id: UUID
    email: EmailStr
    first_name: str
    last_name: Optional[str] = None
    is_active: bool = True
    created_at: Optional[datetime] = None
    last_active_at: Optional[datetime] = None
    roles: List[str] = Field(default_factory=list, description="User roles")

    model_config = ConfigDict(from_attributes=True)


class UserCreateRequest(BaseModel):
    email: EmailStr
    password: str
    first_name: str
    last_name: Optional[str] = None
    roles: List[str] = Field(default_factory=list)


class UserUpdateRequest(BaseModel):
    email: Optional[EmailStr] = None
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    is_active: Optional[bool] = None


class UserResetPasswordRequest(BaseModel):
    password: str = Field(..., min_length=6)


class UserAuthSessionResponse(BaseModel):
    id: UUID
    details: dict = Field(default_factory=dict)
    is_revoked: bool
    created_at: Optional[datetime] = None
    last_active_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class UserRoleUpdateRequest(BaseModel):
    user_id: UUID = Field(..., description="User ID")
    role: str = Field(..., description="Role to assign or remove")
    action: str = Field(..., description="'add' or 'remove'")

    model_config = ConfigDict(from_attributes=True)


class RoleCreateRequest(BaseModel):
    name: str = Field(..., description="Role name", min_length=1)

    model_config = ConfigDict(from_attributes=True)


class RoleResponse(BaseModel):
    id: int
    name: str

    model_config = ConfigDict(from_attributes=True)


class UserOnboardingResponse(BaseModel):
    id: UUID
    email: EmailStr
    first_name: str
    last_name: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class InviteCodeRedemptionResponse(BaseModel):
    id: UUID
    created_at: datetime
    user: Optional[UserOnboardingResponse] = None

    model_config = ConfigDict(from_attributes=True)


class InviteCodeResponse(BaseModel):
    id: UUID
    code: str
    email: Optional[str] = None
    name: Optional[str] = None
    host_name: Optional[str] = None
    email_request: bool = False
    follower_count: Optional[int] = None
    social_url: Optional[str] = None
    is_group_code: bool = False
    region: str
    status: str
    lead_data: dict = Field(default_factory=dict)
    used_by_id: Optional[UUID] = None
    used_at: Optional[datetime] = None
    latest_joined_at: Optional[datetime] = None
    created_at: datetime
    used_by: Optional[UserOnboardingResponse] = None
    redemptions: List[InviteCodeRedemptionResponse] = Field(default_factory=list)
    redemption_count: int = 0
    can_delete: bool = False
    can_edit: bool = False
    effective_status: str

    model_config = ConfigDict(from_attributes=True)


class PaginatedInviteesResponse(BaseModel):
    items: List[InviteCodeResponse]
    total: int
    page: int
    page_size: int

    model_config = ConfigDict(from_attributes=True)
