"""Integration tests for registration and token issuance.

These run against a real PostgreSQL instance (see tests/conftest.py).
"""
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.wallet.models import Wallet, WalletStatus

REGISTRATION = {
    "email": "ana@example.com",
    "name": "Ana Souza",
    "password": "uma-senha-forte",
}


class TestRegister:
    async def test_creates_the_user(self, client: AsyncClient):
        response = await client.post("/auth/register", json=REGISTRATION)

        assert response.status_code == 201
        body = response.json()
        assert body["email"] == REGISTRATION["email"]
        assert body["name"] == REGISTRATION["name"]
        uuid.UUID(body["id"])

    async def test_never_returns_the_password(self, client: AsyncClient):
        response = await client.post("/auth/register", json=REGISTRATION)

        body = response.json()
        assert "password" not in body
        assert "hashed_password" not in body

    async def test_creates_exactly_one_active_wallet(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        # W-01: the wallet is created together with the account.
        response = await client.post("/auth/register", json=REGISTRATION)
        user_id = uuid.UUID(response.json()["id"])

        wallets = (
            await db_session.execute(select(Wallet).where(Wallet.user_id == user_id))
        ).scalars().all()

        assert len(wallets) == 1
        assert wallets[0].status == WalletStatus.ACTIVE
        assert wallets[0].balance == 0
        assert wallets[0].currency == "BRL"

    async def test_duplicate_email_is_rejected(self, client: AsyncClient):
        await client.post("/auth/register", json=REGISTRATION)
        response = await client.post("/auth/register", json=REGISTRATION)

        assert response.status_code == 409

    async def test_short_password_is_rejected(self, client: AsyncClient):
        response = await client.post(
            "/auth/register", json={**REGISTRATION, "password": "curta"}
        )

        assert response.status_code == 422

    async def test_password_over_the_bcrypt_limit_is_rejected(self, client: AsyncClient):
        # bcrypt ignores everything past 72 bytes; accepting a longer password
        # would let its 72-byte prefix authenticate.
        response = await client.post(
            "/auth/register", json={**REGISTRATION, "password": "a" * 73}
        )

        assert response.status_code == 422

    async def test_malformed_email_is_rejected(self, client: AsyncClient):
        response = await client.post(
            "/auth/register", json={**REGISTRATION, "email": "not-an-email"}
        )

        assert response.status_code == 422


class TestLogin:
    async def test_returns_a_bearer_token(self, client: AsyncClient):
        await client.post("/auth/register", json=REGISTRATION)

        response = await client.post(
            "/auth/token",
            data={
                "username": REGISTRATION["email"],
                "password": REGISTRATION["password"],
            },
        )

        assert response.status_code == 200
        body = response.json()
        assert body["token_type"] == "bearer"
        assert body["access_token"]

    async def test_wrong_password_is_rejected(self, client: AsyncClient):
        await client.post("/auth/register", json=REGISTRATION)

        response = await client.post(
            "/auth/token",
            data={"username": REGISTRATION["email"], "password": "senha-errada"},
        )

        assert response.status_code == 401

    async def test_unknown_email_is_rejected(self, client: AsyncClient):
        response = await client.post(
            "/auth/token",
            data={"username": "ninguem@example.com", "password": "qualquer-senha"},
        )

        assert response.status_code == 401

    async def test_unknown_email_and_wrong_password_are_indistinguishable(
        self, client: AsyncClient
    ):
        # The response must not reveal whether the address is registered.
        await client.post("/auth/register", json=REGISTRATION)

        wrong_password = await client.post(
            "/auth/token",
            data={"username": REGISTRATION["email"], "password": "senha-errada"},
        )
        unknown_email = await client.post(
            "/auth/token",
            data={"username": "ninguem@example.com", "password": "senha-errada"},
        )

        assert wrong_password.status_code == unknown_email.status_code
        assert wrong_password.json() == unknown_email.json()
