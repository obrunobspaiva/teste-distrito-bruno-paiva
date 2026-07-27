from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.models import User
from src.auth.schemas import Token, UserCreate, UserResponse
from src.auth.service import (
    create_access_token,
    get_user_by_email,
    hash_password,
    pwd_context,
    verify_password,
)
from src.database import get_session
from src.wallet.models import Wallet

router = APIRouter()


@router.post("/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
async def register(body: UserCreate, session: AsyncSession = Depends(get_session)):
    email_taken = HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Email already registered",
    )

    if await get_user_by_email(session, body.email) is not None:
        raise email_taken

    user = User(
        email=body.email,
        name=body.name,
        hashed_password=hash_password(body.password),
    )
    session.add(user)

    try:
        await session.flush()
    except IntegrityError:
        # Two concurrent registrations for the same address: the check above
        # passed for both, and the unique index settles it.
        await session.rollback()
        raise email_taken

    # W-01: a user always has exactly one wallet, created with the account so no
    # later endpoint has to cope with a user that has none.
    session.add(Wallet(user_id=user.id))
    await session.commit()
    await session.refresh(user)

    return user


@router.post("/token", response_model=Token)
async def login(
    form_data: OAuth2PasswordRequestForm = Depends(),
    session: AsyncSession = Depends(get_session),
):
    invalid_credentials = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Incorrect email or password",
        headers={"WWW-Authenticate": "Bearer"},
    )

    # OAuth2's form field is called `username`; we authenticate by email.
    user = await get_user_by_email(session, form_data.username)

    if user is None:
        # Burn a comparable amount of time so an unregistered address cannot be
        # told apart from a wrong password by how fast the request comes back.
        pwd_context.dummy_verify()
        raise invalid_credentials

    if not verify_password(form_data.password, user.hashed_password):
        raise invalid_credentials

    return Token(access_token=create_access_token(user.id))
