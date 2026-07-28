import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, EmailStr, Field

from src.wallet.models import TransactionStatus, TransactionType, WalletStatus


class WalletResponse(BaseModel):
    id: uuid.UUID
    balance: Decimal
    currency: str
    status: WalletStatus
    updated_at: datetime

    model_config = {"from_attributes": True}


class DepositRequest(BaseModel):
    amount: Decimal = Field(gt=0, decimal_places=2)
    currency: str = "BRL"
    # D-01 has the caller pick a payment method; which values are accepted is
    # up to the configured gateway.
    payment_method: str = "card"
    description: str | None = None


class WithdrawRequest(BaseModel):
    amount: Decimal = Field(gt=0, decimal_places=2)
    destination: dict  # bank account or PIX key details
    description: str | None = None


class TransferRequest(BaseModel):
    amount: Decimal = Field(gt=0, decimal_places=2)
    recipient_email: EmailStr
    description: str | None = None


class TransactionResponse(BaseModel):
    id: uuid.UUID
    type: TransactionType
    amount: Decimal
    # H-03 requires the currency on every record. It is not a column on
    # `transactions` (see the reference DDL) — a transaction is always in its
    # wallet's currency, so it is filled in from there.
    currency: str
    status: TransactionStatus
    description: str | None
    counterpart_transaction_id: uuid.UUID | None
    gateway_reference: str | None
    created_at: datetime

    model_config = {"from_attributes": True}


class DepositResponse(TransactionResponse):
    """The deposit record plus the one-time handoff the client needs.

    `client_secret` is what lets the caller finish the payment with the
    *publishable* key — the secret key never leaves the server. Without it the
    deposit could be created but never paid, so the flow would be unfinishable
    from outside.

    Returned only when the deposit is created: the listing endpoints keep using
    TransactionResponse, so it is never handed out again.
    """

    client_secret: str | None = None


class TransactionListResponse(BaseModel):
    items: list[TransactionResponse]
    total: int
    page: int
    page_size: int
