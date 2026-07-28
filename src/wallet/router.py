import uuid
from datetime import datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.models import User
from src.auth.service import get_current_user
from src.database import get_session
from src.gateway.base import PaymentGateway, PaymentGatewayError
from src.gateway.factory import get_gateway
from src.wallet.models import TransactionStatus, TransactionType
from src.wallet.schemas import (
    DepositRequest,
    DepositResponse,
    TransactionListResponse,
    TransactionResponse,
    TransferRequest,
    WalletResponse,
    WithdrawRequest,
)
from src.wallet.service import (
    CurrencyMismatchError,
    InsufficientFundsError,
    RecipientNotFoundError,
    SelfTransferError,
    WalletFrozenError,
    WalletNotFoundError,
    WalletService,
)

router = APIRouter()

# Domain errors carry no HTTP knowledge, which is what keeps the service layer
# unit-testable without a web framework. The translation lives here instead.
ERROR_STATUS = {
    WalletNotFoundError: status.HTTP_404_NOT_FOUND,
    RecipientNotFoundError: status.HTTP_404_NOT_FOUND,
    WalletFrozenError: status.HTTP_409_CONFLICT,
    # 422 spelled out: Starlette renamed the constant and importing either name
    # ties this file to a specific version of it.
    InsufficientFundsError: 422,
    SelfTransferError: 422,
    CurrencyMismatchError: 422,
    # 502: our side is fine, the upstream provider is the one that failed.
    PaymentGatewayError: status.HTTP_502_BAD_GATEWAY,
}


def to_http_error(exc: Exception) -> HTTPException:
    for error_type, http_status in ERROR_STATUS.items():
        if isinstance(exc, error_type):
            return HTTPException(status_code=http_status, detail=str(exc))
    raise exc


def to_response(transaction, currency: str) -> TransactionResponse:
    """Builds the API record, filling the currency in from the wallet (H-03).

    Fields are listed explicitly rather than read off __dict__: an unloaded
    attribute would silently be missing from the response instead of failing.
    """
    return TransactionResponse(
        id=transaction.id,
        type=transaction.type,
        amount=transaction.amount,
        currency=currency,
        status=transaction.status,
        description=transaction.description,
        counterpart_transaction_id=transaction.counterpart_transaction_id,
        gateway_reference=transaction.gateway_reference,
        created_at=transaction.created_at,
    )


def get_wallet_service(
    session: AsyncSession = Depends(get_session),
    gateway: PaymentGateway = Depends(get_gateway),
) -> WalletService:
    return WalletService(session, gateway)


@router.get("/wallet", response_model=WalletResponse)
async def get_wallet(
    current_user: User = Depends(get_current_user),
    service: WalletService = Depends(get_wallet_service),
):
    try:
        return await service.get_wallet(current_user.id)
    except WalletNotFoundError as exc:
        raise to_http_error(exc)


@router.post(
    "/wallet/deposit", response_model=DepositResponse, status_code=status.HTTP_202_ACCEPTED
)
async def deposit(
    body: DepositRequest,
    current_user: User = Depends(get_current_user),
    service: WalletService = Depends(get_wallet_service),
):
    # 202, not 201: the money is not in the wallet yet. It lands when the gateway
    # webhook confirms the payment (D-03).
    try:
        wallet = await service.get_wallet(current_user.id)
        transaction = await service.deposit(current_user.id, body)
    except (
        WalletNotFoundError,
        WalletFrozenError,
        CurrencyMismatchError,
        PaymentGatewayError,
    ) as exc:
        raise to_http_error(exc)

    # The client_secret was captured from the gateway and parked in the
    # transaction metadata; this is the only response that hands it out.
    return DepositResponse(
        **to_response(transaction, wallet.currency).model_dump(),
        client_secret=(transaction.extra_data or {}).get("client_secret"),
    )


@router.post(
    "/wallet/withdraw", response_model=TransactionResponse, status_code=status.HTTP_202_ACCEPTED
)
async def withdraw(
    body: WithdrawRequest,
    current_user: User = Depends(get_current_user),
    service: WalletService = Depends(get_wallet_service),
):
    try:
        wallet = await service.get_wallet(current_user.id)
        transaction = await service.withdraw(current_user.id, body)
    except (
        WalletNotFoundError,
        WalletFrozenError,
        InsufficientFundsError,
        PaymentGatewayError,
    ) as exc:
        raise to_http_error(exc)

    return to_response(transaction, wallet.currency)


@router.post(
    "/wallet/transfer", response_model=TransactionResponse, status_code=status.HTTP_201_CREATED
)
async def transfer(
    body: TransferRequest,
    current_user: User = Depends(get_current_user),
    service: WalletService = Depends(get_wallet_service),
):
    # 201: a transfer settles immediately, with no gateway involved (T-04).
    try:
        wallet = await service.get_wallet(current_user.id)
        debit, _credit = await service.transfer(current_user.id, body)
    except (
        WalletNotFoundError,
        RecipientNotFoundError,
        WalletFrozenError,
        InsufficientFundsError,
        SelfTransferError,
        CurrencyMismatchError,
    ) as exc:
        raise to_http_error(exc)

    # The caller gets their own side of the pair; the credit is reachable from it
    # through counterpart_transaction_id.
    return to_response(debit, wallet.currency)


@router.get("/transactions", response_model=TransactionListResponse)
async def list_transactions(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    type: TransactionType | None = Query(default=None),
    status_filter: TransactionStatus | None = Query(default=None, alias="status"),
    start_date: datetime | None = Query(default=None),
    end_date: datetime | None = Query(default=None),
    min_amount: Decimal | None = Query(default=None, ge=0),
    max_amount: Decimal | None = Query(default=None, ge=0),
    current_user: User = Depends(get_current_user),
    service: WalletService = Depends(get_wallet_service),
):
    try:
        wallet = await service.get_wallet(current_user.id)
    except WalletNotFoundError as exc:
        raise to_http_error(exc)

    items, total = await service.repo.list_transactions(
        wallet.id,
        page=page,
        page_size=page_size,
        type=type,
        status=status_filter,
        start_date=start_date,
        end_date=end_date,
        min_amount=min_amount,
        max_amount=max_amount,
    )

    return TransactionListResponse(
        items=[to_response(tx, wallet.currency) for tx in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/transactions/{transaction_id}", response_model=TransactionResponse)
async def get_transaction(
    transaction_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    service: WalletService = Depends(get_wallet_service),
):
    try:
        wallet = await service.get_wallet(current_user.id)
    except WalletNotFoundError as exc:
        raise to_http_error(exc)

    # Scoped by wallet_id, so asking for someone else's transaction is a 404
    # rather than a leak of its contents.
    transaction = await service.repo.get_transaction(transaction_id, wallet.id)
    if transaction is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")

    return to_response(transaction, wallet.currency)
