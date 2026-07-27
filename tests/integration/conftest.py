import os

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from src.database import Base, get_session
from src.gateway.factory import get_gateway
from src.gateway.stripe_gateway import StripeGateway
from src.main import app
from tests.integration.helpers import TEST_WEBHOOK_SECRET

# A dedicated database, never the one the app uses: the reset_db fixture below
# drops every table between tests. docker-compose ships it as the `db-test`
# service, published on 5433 so it cannot be confused with the dev database.
#
#   docker compose --profile test up -d db-test
#
# Overridden to `db-test:5432` when the suite itself runs inside compose.
TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://wallet:wallet@localhost:5433/wallet_test",
)

# NullPool matters here. pytest-asyncio gives each test its own event loop, and a
# pooled asyncpg connection opened under one loop blows up ("another operation is
# in progress") when a later test reuses it from a different loop. Not pooling
# sidesteps that entirely, and the cost is irrelevant for a test suite.
_engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
_TestSession = async_sessionmaker(_engine, expire_on_commit=False)


@pytest_asyncio.fixture(autouse=True)
async def reset_db():
    async with _engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield


@pytest_asyncio.fixture
async def db_session() -> AsyncSession:
    async with _TestSession() as s:
        yield s


@pytest_asyncio.fixture
async def client(db_session: AsyncSession) -> AsyncClient:
    async def _override_session():
        yield db_session

    def _override_gateway():
        # A real StripeGateway wired to a known secret and a fake API key. Its
        # HTTP calls are intercepted by respx in the tests that make them, while
        # verify_webhook still runs the genuine HMAC check — which is the part
        # worth testing end to end (D-05).
        return StripeGateway(api_key="sk_test_fake", webhook_secret=TEST_WEBHOOK_SECRET)

    app.dependency_overrides[get_session] = _override_session
    app.dependency_overrides[get_gateway] = _override_gateway
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()
