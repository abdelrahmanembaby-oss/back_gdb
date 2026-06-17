"""This file contains the authentication schema for the application."""

import re
from datetime import datetime
from typing import Optional, List
from uuid import UUID
from pydantic import BaseModel, EmailStr, SecretStr, Field, field_validator
from pydantic_core import PydanticCustomError


class Token(BaseModel):
    """Token model for authentication.

    Attributes:
        access_token: The JWT access token.
        token_type: The type of token (always "bearer").
        expires_at: The token expiration timestamp.
    """

    access_token: str = Field(..., description="The JWT access token")
    token_type: str = Field(default="bearer", description="The type of token")
    expires_at: datetime = Field(..., description="The token expiration timestamp")


class TokenPair(BaseModel):
    """Pair of access and refresh tokens.

    Attributes:
        access_token: The JWT access token
        refresh_token: The JWT refresh token
        token_type: The type of token (always "bearer")
        expires_at: Expiry of the access token
        refresh_expires_at: Expiry of the refresh token
    """

    access_token: str = Field(..., description="The JWT access token")
    refresh_token: str = Field(..., description="The JWT refresh token")
    token_type: str = Field(default="bearer", description="The type of token")
    expires_at: datetime = Field(..., description="When the access token expires")
    refresh_expires_at: datetime = Field(..., description="When the refresh token expires")


class RefreshTokenResponse(BaseModel):
    """Response model for login endpoint.

    Attributes:
        access_token: The JWT access token
        token_type: The type of token (always "bearer")
        expires_at: When the token expires
        refresh_token: The JWT access token
    """

    access_token: str
    token_type: str = "bearer"
    expires_at: datetime
    refresh_token: str


class UserCreate(BaseModel):
    """Request model for user registration.

    Attributes:
        email: User's email address
        password: User's password
        first_name: User's first name. Required.
        last_name: User's last name. Optional.
    """

    email: EmailStr = Field(..., description="User's email address")
    password: SecretStr = Field(..., description="User's password")
    first_name: str = Field(..., description="User's first name")
    last_name: Optional[str] = Field(None, description="Optional last name")
    otp: Optional[str] = Field(None, description="OTP code for verification")
    referral_code: Optional[str] = Field(None, description="Optional referral code from friend")
    invite_code: Optional[str] = Field(None, description="Mandatory invite code for onboarding")

    @field_validator("password")
    @classmethod
    def validate_password(cls, v: SecretStr) -> SecretStr:
        """Validate password strength.

        Args:
            v: The password to validate

        Returns:
            SecretStr: The validated password

        Raises:
            PydanticCustomError: If the password does not meet strength requirements
        """
        password = v.get_secret_value()

        # Check for minimum length
        if len(password) < 8:
            raise PydanticCustomError("password_too_short", "Password must be at least 8 characters long")

        # Must contain uppercase
        if not re.search(r"[A-Z]", password):
            raise PydanticCustomError(
                "password_missing_uppercase", "Password must contain at least one uppercase letter"
            )

        # Must contain lowercase
        if not re.search(r"[a-z]", password):
            raise PydanticCustomError(
                "password_missing_lowercase", "Password must contain at least one lowercase letter"
            )

        # Must contain number
        if not re.search(r"[0-9]", password):
            raise PydanticCustomError("password_missing_number", "Password must contain at least one number")

        # Must contain special character
        if not re.search(r'[^A-Za-z0-9]', password):
            raise PydanticCustomError(
                "password_missing_special", "Password must contain at least one special character"
            )

        return v


class UserResponse(BaseModel):
    id: UUID
    email: EmailStr
    first_name: str
    last_name: Optional[str] = None
    profile_picture: Optional[str] = None
    roles: List[str] = Field(default_factory=list, description="User roles")
    referral_code: str
    current_credit_balance: float


class SessionInfo(BaseModel):
    """Safe representation of an active session for UI selection."""
    id: UUID
    last_active_at: datetime
    # 🚀 Metadata from JSONB details
    details: dict = Field(default_factory=dict)


class AuthResponse(BaseModel):
    user: UserResponse
    tokens: TokenPair


class ForgotPasswordRequest(BaseModel):
    """Request model for forgot password endpoint.

    Attributes:
        email: User's email address
    """

    email: EmailStr = Field(..., description="User's email address")


class ForgotPasswordResponse(BaseModel):
    """Response model for forgot password endpoint.

    Attributes:
        message: The message to return to the user
    """

    message: str = Field(..., description="The message to return to the user")


class ResetPasswordRequest(BaseModel):
    """Request model for reset password endpoint.

    Attributes:
        token: The token to reset the password
        new_password: User's new password
    """

    token: str = Field(..., description="The token to reset the password")
    new_password: SecretStr = Field(..., description="User's new password")


class ResetPasswordResponse(BaseModel):
    """Response model for reset password endpoint.

    Attributes:
        message: The message to return to the user
    """

    message: str = Field(..., description="The message to return to the user")


class OTPRequest(BaseModel):
    """Request model for generating an OTP."""
    email: EmailStr
    purpose: str = Field(default="register", pattern="^(register|login)$", description="Purpose of the OTP (register|login)")
    invite_code: Optional[str] = Field(None, description="Invite code required for registration")


class InviteValidationRequest(BaseModel):
    """Request model for validating an invite code."""
    code: str = Field(..., description="Invite code to validate")


class InviteValidationResponse(BaseModel):
    """Response model for invite validation."""
    valid: bool = Field(..., description="Whether the invite code is valid")


class OTPVerify(BaseModel):
    """Request model for verifying an OTP."""
    email: EmailStr
    otp: str = Field(..., min_length=6, max_length=6, description="The 6-digit OTP code")
    purpose: str = Field(default="register", pattern="^(register|login)$", description="Purpose of the OTP (register|login)")
