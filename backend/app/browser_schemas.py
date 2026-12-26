from datetime import datetime

from pydantic import BaseModel, EmailStr, Field, field_validator


class IdentityUserRead(BaseModel):
    id: str
    email: EmailStr
    name: str
    avatar_url: str | None
    is_active: bool
    created_at: datetime
    updated_at: datetime


class BrowserSessionResponse(BaseModel):
    expires_in: int
    user: IdentityUserRead


class InternalAuthTokenResponse(BrowserSessionResponse):
    access_token: str
    token_type: str = "Bearer"
    refresh_token: str


class RegisterRequest(BaseModel):
    email: EmailStr
    name: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=8, max_length=128)

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Name cannot be empty")
        return normalized


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)
