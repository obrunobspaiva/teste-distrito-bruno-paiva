"""
Unit tests for WalletService.

These tests must NOT use a real database or make real HTTP calls.
Use fakes/stubs for WalletRepository and PaymentGateway.
"""
import uuid
from decimal import Decimal

import pytest

from src.gateway.base import PaymentGatewayError, PaymentIntent
from src.wallet.models import Transaction, TransactionStatus, TransactionType, Wallet, WalletStatus
from src.wallet.schemas import DepositRequest, TransferRequest, WithdrawRequest
from src.wallet.service import (
    CurrencyMismatchError,
    InsufficientFundsError,
    RecipientNotFoundError,
    SelfTransferError,
    WalletFrozenError,
    WalletNotFoundError,
    WalletService,
)


# ---------------------------------------------------------------------------
# Fakes — implement these as part of your submission
# ---------------------------------------------------------------------------

class FakeSession:
    """Stands in for AsyncSession. Only commit/rollback are ever reached."""

    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


class FakeWalletRepository:
    """In-memory replacement for WalletRepository."""

    def __init__(self) -> None:
        self.wallets: dict[uuid.UUID, Wallet] = {}
        self.wallets_by_email: dict[str, Wallet] = {}
        self.transactions: list[Transaction] = []
        # Records the order rows were locked in, so the deadlock-avoidance
        # ordering can be asserted.
        self.lock_order: list[uuid.UUID] = []

    def add_wallet(
        self,
        *,
        balance: str = "0.00",
        status: str = WalletStatus.ACTIVE,
        currency: str = "BRL",
        email: str | None = None,
    ) -> Wallet:
        wallet = Wallet(
            id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            balance=Decimal(balance),
            currency=currency,
            status=status,
        )
        self.wallets[wallet.id] = wallet
        if email:
            self.wallets_by_email[email] = wallet
        return wallet

    async def get_by_user_id(self, user_id: uuid.UUID) -> Wallet | None:
        return next((w for w in self.wallets.values() if w.user_id == user_id), None)

    async def get_by_user_email(self, email: str) -> Wallet | None:
        return self.wallets_by_email.get(email)

    async def get_for_update(self, wallet_id: uuid.UUID) -> Wallet | None:
        self.lock_order.append(wallet_id)
        return self.wallets.get(wallet_id)

    async def create_transaction(self, **kwargs) -> Transaction:
        # The real repository lets the database assign the id; here it is set up
        # front so linking two transactions together still works.
        tx = Transaction(id=uuid.uuid4(), **kwargs)
        self.transactions.append(tx)
        return tx


class FakeGateway:
    """Stub PaymentGateway that returns predictable results without HTTP calls."""

    def __init__(self, *, fail: bool = False, observer=None) -> None:
        self.fail = fail
        # Invoked at the moment the gateway is called, so a test can inspect the
        # balance as it stood *during* the external call.
        self.observer = observer
        self.deposit_calls: list[dict] = []
        self.payout_calls: list[dict] = []

    async def create_deposit_intent(self, amount, currency, metadata) -> PaymentIntent:
        self.deposit_calls.append({"amount": amount, "currency": currency, "metadata": metadata})
        if self.observer:
            self.observer()
        if self.fail:
            raise PaymentGatewayError("gateway refused the deposit")
        return PaymentIntent(
            gateway_reference="pi_fake_deposit",
            client_secret="cs_fake",
            status="requires_payment_method",
        )

    async def create_payout(self, amount, destination, metadata) -> PaymentIntent:
        self.payout_calls.append(
            {"amount": amount, "destination": destination, "metadata": metadata}
        )
        if self.observer:
            self.observer()
        if self.fail:
            raise PaymentGatewayError("gateway refused the payout")
        return PaymentIntent(
            gateway_reference="po_fake_payout", client_secret=None, status="pending"
        )

    def verify_webhook(self, payload: bytes, signature: str) -> dict:
        return {}


def build_service(repo: FakeWalletRepository, gateway: FakeGateway) -> WalletService:
    service = WalletService(FakeSession(), gateway)
    service.repo = repo
    return service


# ---------------------------------------------------------------------------
# Deposit tests
# ---------------------------------------------------------------------------

class TestDeposit:
    async def test_creates_pending_transaction_with_gateway_reference(self):
        repo = FakeWalletRepository()
        wallet = repo.add_wallet(balance="100.00")
        service = build_service(repo, FakeGateway())

        tx = await service.deposit(wallet.user_id, DepositRequest(amount=Decimal("50.00")))

        assert tx.status == TransactionStatus.PENDING
        assert tx.type == TransactionType.DEPOSIT
        assert tx.gateway_reference == "pi_fake_deposit"
        # D-02: nothing is credited until the webhook confirms the payment.
        assert wallet.balance == Decimal("100.00")
        assert tx.balance_before == tx.balance_after == Decimal("100.00")

    async def test_passes_transaction_id_to_the_gateway(self):
        # The webhook correlates back to the transaction through this metadata.
        repo = FakeWalletRepository()
        wallet = repo.add_wallet()
        gateway = FakeGateway()
        service = build_service(repo, gateway)

        tx = await service.deposit(wallet.user_id, DepositRequest(amount=Decimal("10.00")))

        assert gateway.deposit_calls[0]["metadata"]["transaction_id"] == str(tx.id)

    async def test_gateway_failure_marks_failed_and_leaves_balance_untouched(self):
        # D-04
        repo = FakeWalletRepository()
        wallet = repo.add_wallet(balance="100.00")
        service = build_service(repo, FakeGateway(fail=True))

        with pytest.raises(PaymentGatewayError):
            await service.deposit(wallet.user_id, DepositRequest(amount=Decimal("50.00")))

        assert wallet.balance == Decimal("100.00")
        assert repo.transactions[0].status == TransactionStatus.FAILED

    async def test_raises_when_wallet_frozen(self):
        repo = FakeWalletRepository()
        wallet = repo.add_wallet(status=WalletStatus.FROZEN)
        service = build_service(repo, FakeGateway())

        with pytest.raises(WalletFrozenError):
            await service.deposit(wallet.user_id, DepositRequest(amount=Decimal("10.00")))

    async def test_raises_when_wallet_closed(self):
        repo = FakeWalletRepository()
        wallet = repo.add_wallet(status=WalletStatus.CLOSED)
        service = build_service(repo, FakeGateway())

        with pytest.raises(WalletFrozenError):
            await service.deposit(wallet.user_id, DepositRequest(amount=Decimal("10.00")))

    async def test_raises_when_wallet_not_found(self):
        service = build_service(FakeWalletRepository(), FakeGateway())

        with pytest.raises(WalletNotFoundError):
            await service.deposit(uuid.uuid4(), DepositRequest(amount=Decimal("10.00")))

    async def test_raises_on_currency_mismatch(self):
        # Multi-currency conversion is out of scope, so a mismatch is refused
        # rather than silently treated as the same money.
        repo = FakeWalletRepository()
        wallet = repo.add_wallet(currency="BRL")
        service = build_service(repo, FakeGateway())

        with pytest.raises(CurrencyMismatchError):
            await service.deposit(
                wallet.user_id, DepositRequest(amount=Decimal("10.00"), currency="USD")
            )


# ---------------------------------------------------------------------------
# Withdrawal tests
# ---------------------------------------------------------------------------

class TestWithdraw:
    async def test_debits_balance_before_gateway_call(self):
        # S-03: the money must already be reserved while the payout is in flight.
        repo = FakeWalletRepository()
        wallet = repo.add_wallet(balance="100.00")

        seen = {}
        gateway = FakeGateway(observer=lambda: seen.update(balance=wallet.balance))
        service = build_service(repo, gateway)

        await service.withdraw(
            wallet.user_id,
            WithdrawRequest(amount=Decimal("30.00"), destination={"pix_key": "x@y.com"}),
        )

        assert seen["balance"] == Decimal("70.00")
        assert wallet.balance == Decimal("70.00")

    async def test_creates_pending_transaction_with_gateway_reference(self):
        repo = FakeWalletRepository()
        wallet = repo.add_wallet(balance="100.00")
        service = build_service(repo, FakeGateway())

        tx = await service.withdraw(
            wallet.user_id,
            WithdrawRequest(amount=Decimal("30.00"), destination={"pix_key": "x@y.com"}),
        )

        assert tx.type == TransactionType.WITHDRAWAL
        assert tx.status == TransactionStatus.PENDING
        assert tx.gateway_reference == "po_fake_payout"
        assert tx.balance_before == Decimal("100.00")
        assert tx.balance_after == Decimal("70.00")

    async def test_raises_on_insufficient_funds(self):
        # S-02
        repo = FakeWalletRepository()
        wallet = repo.add_wallet(balance="10.00")
        service = build_service(repo, FakeGateway())

        with pytest.raises(InsufficientFundsError):
            await service.withdraw(
                wallet.user_id,
                WithdrawRequest(amount=Decimal("30.00"), destination={"pix_key": "x@y.com"}),
            )

        assert wallet.balance == Decimal("10.00")

    async def test_exact_balance_is_allowed(self):
        # The boundary: balance == amount must succeed and leave zero, not fail.
        repo = FakeWalletRepository()
        wallet = repo.add_wallet(balance="30.00")
        service = build_service(repo, FakeGateway())

        await service.withdraw(
            wallet.user_id,
            WithdrawRequest(amount=Decimal("30.00"), destination={"pix_key": "x@y.com"}),
        )

        assert wallet.balance == Decimal("0.00")

    async def test_releases_reservation_on_gateway_failure(self):
        # S-04
        repo = FakeWalletRepository()
        wallet = repo.add_wallet(balance="100.00")
        service = build_service(repo, FakeGateway(fail=True))

        with pytest.raises(PaymentGatewayError):
            await service.withdraw(
                wallet.user_id,
                WithdrawRequest(amount=Decimal("30.00"), destination={"pix_key": "x@y.com"}),
            )

        assert wallet.balance == Decimal("100.00")
        assert repo.transactions[0].status == TransactionStatus.FAILED

    async def test_raises_when_wallet_frozen(self):
        repo = FakeWalletRepository()
        wallet = repo.add_wallet(balance="100.00", status=WalletStatus.FROZEN)
        service = build_service(repo, FakeGateway())

        with pytest.raises(WalletFrozenError):
            await service.withdraw(
                wallet.user_id,
                WithdrawRequest(amount=Decimal("10.00"), destination={"pix_key": "x@y.com"}),
            )

    async def test_locks_the_wallet_row(self):
        repo = FakeWalletRepository()
        wallet = repo.add_wallet(balance="100.00")
        service = build_service(repo, FakeGateway())

        await service.withdraw(
            wallet.user_id,
            WithdrawRequest(amount=Decimal("10.00"), destination={"pix_key": "x@y.com"}),
        )

        assert wallet.id in repo.lock_order


# ---------------------------------------------------------------------------
# Transfer tests
# ---------------------------------------------------------------------------

class TestTransfer:
    def _pair(self, sender_balance="100.00", recipient_balance="50.00"):
        repo = FakeWalletRepository()
        sender = repo.add_wallet(balance=sender_balance)
        recipient = repo.add_wallet(balance=recipient_balance, email="bob@example.com")
        return repo, sender, recipient

    async def test_debit_and_credit_are_linked(self):
        # T-05
        repo, sender, _ = self._pair()
        service = build_service(repo, FakeGateway())

        debit, credit = await service.transfer(
            sender.user_id,
            TransferRequest(amount=Decimal("25.00"), recipient_email="bob@example.com"),
        )

        assert debit.type == TransactionType.TRANSFER_DEBIT
        assert credit.type == TransactionType.TRANSFER_CREDIT
        assert debit.counterpart_transaction_id == credit.id
        assert credit.counterpart_transaction_id == debit.id

    async def test_total_supply_is_conserved(self):
        repo, sender, recipient = self._pair()
        before = sender.balance + recipient.balance
        service = build_service(repo, FakeGateway())

        await service.transfer(
            sender.user_id,
            TransferRequest(amount=Decimal("25.00"), recipient_email="bob@example.com"),
        )

        assert sender.balance == Decimal("75.00")
        assert recipient.balance == Decimal("75.00")
        assert sender.balance + recipient.balance == before

    async def test_never_calls_the_gateway(self):
        # T-04: transfers are internal.
        repo, sender, _ = self._pair()
        gateway = FakeGateway()
        service = build_service(repo, gateway)

        await service.transfer(
            sender.user_id,
            TransferRequest(amount=Decimal("25.00"), recipient_email="bob@example.com"),
        )

        assert gateway.deposit_calls == []
        assert gateway.payout_calls == []

    async def test_both_transactions_are_completed_immediately(self):
        repo, sender, _ = self._pair()
        service = build_service(repo, FakeGateway())

        debit, credit = await service.transfer(
            sender.user_id,
            TransferRequest(amount=Decimal("25.00"), recipient_email="bob@example.com"),
        )

        assert debit.status == TransactionStatus.COMPLETED
        assert credit.status == TransactionStatus.COMPLETED

    async def test_locks_wallets_in_a_deterministic_order(self):
        # Two transfers in opposite directions must lock the same row first,
        # otherwise concurrent A->B and B->A deadlock each other.
        repo, alice, bob = self._pair()
        repo.wallets_by_email["alice@example.com"] = alice
        service = build_service(repo, FakeGateway())

        await service.transfer(
            alice.user_id,
            TransferRequest(amount=Decimal("10.00"), recipient_email="bob@example.com"),
        )
        forward = list(repo.lock_order)

        repo.lock_order.clear()
        await service.transfer(
            bob.user_id,
            TransferRequest(amount=Decimal("10.00"), recipient_email="alice@example.com"),
        )
        backward = list(repo.lock_order)

        assert forward == backward
        assert forward == sorted([alice.id, bob.id], key=str)

    async def test_raises_on_insufficient_funds(self):
        # T-02
        repo, sender, recipient = self._pair(sender_balance="10.00")
        service = build_service(repo, FakeGateway())

        with pytest.raises(InsufficientFundsError):
            await service.transfer(
                sender.user_id,
                TransferRequest(amount=Decimal("25.00"), recipient_email="bob@example.com"),
            )

        assert sender.balance == Decimal("10.00")
        assert recipient.balance == Decimal("50.00")

    async def test_raises_when_recipient_not_found(self):
        repo, sender, _ = self._pair()
        service = build_service(repo, FakeGateway())

        with pytest.raises(RecipientNotFoundError):
            await service.transfer(
                sender.user_id,
                TransferRequest(amount=Decimal("25.00"), recipient_email="ninguem@example.com"),
            )

    async def test_raises_when_sending_to_yourself(self):
        repo, sender, _ = self._pair()
        repo.wallets_by_email["self@example.com"] = sender
        service = build_service(repo, FakeGateway())

        with pytest.raises(SelfTransferError):
            await service.transfer(
                sender.user_id,
                TransferRequest(amount=Decimal("25.00"), recipient_email="self@example.com"),
            )

    async def test_raises_when_recipient_wallet_is_frozen(self):
        repo, sender, recipient = self._pair()
        recipient.status = WalletStatus.FROZEN
        service = build_service(repo, FakeGateway())

        with pytest.raises(WalletFrozenError):
            await service.transfer(
                sender.user_id,
                TransferRequest(amount=Decimal("25.00"), recipient_email="bob@example.com"),
            )

        assert sender.balance == Decimal("100.00")
