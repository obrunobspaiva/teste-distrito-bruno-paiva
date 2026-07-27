import uuid

from pydantic import BaseModel, EmailStr, Field, field_validator

# bcrypt hashes at most 72 bytes and silently ignores everything past that, so a
# longer password would authenticate from its 72-byte prefix alone.
BCRYPT_MAX_PASSWORD_BYTES = 72


class UserCreate(BaseModel):
    email: EmailStr
    name: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=8)

    @field_validator("password")
    @classmethod
    def password_must_fit_bcrypt(cls, value: str) -> str:
        # Measured in bytes, not characters: accented or emoji passwords take
        # more than one byte each and would otherwise slip past a length check.
        if len(value.encode("utf-8")) > BCRYPT_MAX_PASSWORD_BYTES:
            raise ValueError(
                f"password must not exceed {BCRYPT_MAX_PASSWORD_BYTES} bytes when UTF-8 encoded"
            )
        return value


class UserResponse(BaseModel):
    id: uuid.UUID
    email: str
    name: str

    model_config = {"from_attributes": True}


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"
