from fastapi import FastAPI

from src.auth.router import router as auth_router
from src.gateway.webhook_handler import router as webhook_router
from src.logging_config import configure_logging
from src.wallet.router import router as wallet_router
from src.agent.router import router as agent_router


def create_app() -> FastAPI:
    # Without this the service's state-change events are dropped: application
    # loggers have no handler by default, so INFO never reaches stdout.
    configure_logging()

    app = FastAPI(
        title="Digital Wallet API",
        version="0.1.0",
        description="Digital Wallet with payment gateway integration and AI insights agent.",
    )

    app.include_router(auth_router, prefix="/auth", tags=["auth"])
    app.include_router(wallet_router, tags=["wallet"])
    app.include_router(webhook_router, tags=["webhooks"])
    app.include_router(agent_router, prefix="/agent", tags=["agent"])

    return app


app = create_app()
