import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from src.gateway.base import PaymentGateway, PaymentGatewayError
from src.wallet.models import Transaction, TransactionStatus, TransactionType, Wallet, WalletStatus
from src.wallet.repository import WalletRepository
from src.wallet.schemas import DepositRequest, TransferRequest, WithdrawRequest

logger = logging.getLogger(__name__)


class InsufficientFundsError(Exception):
    pass


class WalletNotFoundError(Exception):
    pass


class WalletFrozenError(Exception):
    pass


class RecipientNotFoundError(Exception):
    pass


class SelfTransferError(Exception):
    pass


class CurrencyMismatchError(Exception):
    pass


def _log_state_change(tx: Transaction, event: str, **extra) -> None:
    """One structured line per transaction state change (observability NFR)."""
    logger.info(
        event,
        extra={
            "transaction_id": str(tx.id),
            "wallet_id": str(tx.wallet_id),
            "transaction_type": tx.type,
            "transaction_status": tx.status,
            "amount": str(tx.amount),
            **extra,
        },
    )


class WalletService:
    def __init__(self, session: AsyncSession, gateway: PaymentGateway):
        self.repo = WalletRepository(session)
        self.session = session
        self.gateway = gateway

    async def get_wallet(self, user_id: uuid.UUID) -> Wallet:
        wallet = await self.repo.get_by_user_id(user_id)
        if not wallet:
            raise WalletNotFoundError(f"No wallet found for user {user_id}")
        return wallet

    async def deposit(self, user_id: uuid.UUID, request: DepositRequest) -> Transaction:
        """Starts a deposit. The balance moves only once the webhook confirms it.

        D-02: the PENDING transaction is recorded before the gateway is called, so
        a crash mid-call still leaves something to reconcile against.
        D-04: a gateway failure marks the transaction FAILED and never touches the
        balance.
        """
        wallet = await self.get_wallet(user_id)
        self._assert_active(wallet)

        if request.currency != wallet.currency:
            raise CurrencyMismatchError(
                f"Wallet is in {wallet.currency}, deposit requested in {request.currency}"
            )

        # balance_before == balance_after: a pending deposit has moved nothing yet.
        # The webhook rewrites both when it credits the money (D-03).
        tx = await self.repo.create_transaction(
            wallet_id=wallet.id,
            type=TransactionType.DEPOSIT,
            amount=request.amount,
            balance_before=wallet.balance,
            balance_after=wallet.balance,
            status=TransactionStatus.PENDING,
            description=request.description,
            extra_data={"payment_method": request.payment_method},
        )

        try:
            intent = await self.gateway.create_deposit_intent(
                amount=request.amount,
                currency=request.currency,
                # The transaction id travels to the provider and comes back on the
                # webhook, which is what lets the two be correlated.
                metadata={"transaction_id": str(tx.id), "wallet_id": str(wallet.id)},
            )
        except PaymentGatewayError as exc:
            tx.status = TransactionStatus.FAILED
            tx.extra_data = {**(tx.extra_data or {}), "error": str(exc)}
            await self.session.commit()
            _log_state_change(tx, "deposit.gateway_failed", error=str(exc))
            raise

        tx.gateway_reference = intent.gateway_reference
        tx.extra_data = {
            **(tx.extra_data or {}),
            "client_secret": intent.client_secret,
            "gateway_status": intent.status,
        }
        await self.session.commit()
        _log_state_change(tx, "deposit.pending", gateway_reference=intent.gateway_reference)

        return tx

    async def withdraw(self, user_id: uuid.UUID, request: WithdrawRequest) -> Transaction:
        """Reserves the money, then asks the gateway to pay it out.

        S-03: the debit is committed *before* the external call. If the process
        dies mid-payout the money stays reserved rather than becoming spendable
        twice — the safe direction to fail in a wallet.
        S-04: a payout failure hands the reservation back.
        """
        wallet = await self.get_wallet(user_id)

        # Re-read under a row lock; the unlocked read above may already be stale.
        locked = await self.repo.get_for_update(wallet.id)
        if locked is None:
            raise WalletNotFoundError(f"No wallet found for user {user_id}")
        self._assert_active(locked)

        if locked.balance < request.amount:
            raise InsufficientFundsError(
                f"Balance {locked.balance} is short of the requested {request.amount}"
            )

        balance_before = locked.balance
        locked.balance = balance_before - request.amount

        tx = await self.repo.create_transaction(
            wallet_id=locked.id,
            type=TransactionType.WITHDRAWAL,
            amount=request.amount,
            balance_before=balance_before,
            balance_after=locked.balance,
            status=TransactionStatus.PENDING,
            description=request.description,
            extra_data={"destination": request.destination},
        )
        # Commit releases the row lock. Holding it across a network call to the
        # payment provider would block every other operation on this wallet for
        # as long as the provider takes to answer.
        await self.session.commit()
        _log_state_change(tx, "withdrawal.reserved", balance_before=str(balance_before))

        try:
            intent = await self.gateway.create_payout(
                amount=request.amount,
                destination=request.destination,
                metadata={"transaction_id": str(tx.id), "wallet_id": str(locked.id)},
            )
        except PaymentGatewayError as exc:
            await self._release_reservation(tx, reason=str(exc))
            raise

        tx.gateway_reference = intent.gateway_reference
        tx.extra_data = {**(tx.extra_data or {}), "gateway_status": intent.status}
        await self.session.commit()
        _log_state_change(tx, "withdrawal.pending", gateway_reference=intent.gateway_reference)

        return tx

    async def transfer(
        self, sender_user_id: uuid.UUID, request: TransferRequest
    ) -> tuple[Transaction, Transaction]:
        """Moves money between two wallets in one atomic step (T-03, T-04)."""
        sender = await self.get_wallet(sender_user_id)

        recipient = await self.repo.get_by_user_email(request.recipient_email)
        if recipient is None:
            raise RecipientNotFoundError(f"No wallet found for {request.recipient_email}")

        if recipient.id == sender.id:
            raise SelfTransferError("Cannot transfer to your own wallet")

        if sender.currency != recipient.currency:
            raise CurrencyMismatchError(
                "Transfers between wallets of different currencies are not supported"
            )

        # Both rows get locked in one globally consistent order. Without this,
        # A->B and B->A running at the same moment each hold the lock the other
        # one needs and PostgreSQL kills one as a deadlock. Ordering by wallet id
        # makes every transfer in the system grab the same row first, so they
        # queue up instead of colliding.
        first_id, second_id = sorted([sender.id, recipient.id], key=str)
        await self.repo.get_for_update(first_id)
        await self.repo.get_for_update(second_id)

        # Those locking reads refreshed both rows in the session's identity map,
        # so `sender` and `recipient` now hold the values that were just locked.
        self._assert_active(sender)
        self._assert_active(recipient)

        if sender.balance < request.amount:
            raise InsufficientFundsError(
                f"Balance {sender.balance} is short of the requested {request.amount}"
            )

        sender_before = sender.balance
        recipient_before = recipient.balance
        sender.balance = sender_before - request.amount
        recipient.balance = recipient_before + request.amount

        debit = await self.repo.create_transaction(
            wallet_id=sender.id,
            type=TransactionType.TRANSFER_DEBIT,
            amount=request.amount,
            balance_before=sender_before,
            balance_after=sender.balance,
            status=TransactionStatus.COMPLETED,
            description=request.description,
            extra_data={"counterpart_email": request.recipient_email},
        )
        credit = await self.repo.create_transaction(
            wallet_id=recipient.id,
            type=TransactionType.TRANSFER_CREDIT,
            amount=request.amount,
            balance_before=recipient_before,
            balance_after=recipient.balance,
            status=TransactionStatus.COMPLETED,
            description=request.description,
            counterpart_transaction_id=debit.id,
            extra_data={"counterpart_wallet_id": str(sender.id)},
        )
        # T-05: linked from both sides, so either record leads to the other.
        debit.counterpart_transaction_id = credit.id

        await self.session.commit()
        _log_state_change(debit, "transfer.completed", counterpart_transaction_id=str(credit.id))

        return debit, credit

    # -- webhook-driven settlement -------------------------------------------
    #
    # All four take the gateway reference rather than a transaction id: that is
    # the only identifier the provider knows, and its UNIQUE constraint is what
    # makes these operations idempotent (D-05). Each one returns None when the
    # reference is unknown, so the endpoint can still answer 200 and stop the
    # provider from retrying forever.

    async def confirm_deposit(self, gateway_reference: str) -> Transaction | None:
        """Credits a deposit the provider has confirmed (D-03)."""
        tx = await self.repo.get_by_gateway_reference(gateway_reference)
        if tx is None:
            logger.warning("webhook.unknown_reference", extra={"gateway_reference": gateway_reference})
            return None

        # Idempotency: a replayed webhook finds the transaction already settled
        # and credits nothing a second time.
        if tx.status != TransactionStatus.PENDING:
            _log_state_change(tx, "deposit.confirm_ignored_already_settled")
            return tx

        wallet = await self.repo.get_for_update(tx.wallet_id)
        if wallet is None:
            raise WalletNotFoundError(f"Wallet {tx.wallet_id} disappeared")

        balance_before = wallet.balance
        wallet.balance = balance_before + tx.amount

        # Rewritten at settlement time: the balances captured when the deposit
        # was created are stale by now, since other operations may have run.
        tx.balance_before = balance_before
        tx.balance_after = wallet.balance
        tx.status = TransactionStatus.COMPLETED

        await self.session.commit()
        _log_state_change(tx, "deposit.completed", balance_before=str(balance_before))
        return tx

    async def fail_deposit(self, gateway_reference: str, reason: str) -> Transaction | None:
        """Marks a deposit the provider rejected (D-04). The balance never moved."""
        tx = await self.repo.get_by_gateway_reference(gateway_reference)
        if tx is None:
            return None
        if tx.status != TransactionStatus.PENDING:
            return tx

        tx.status = TransactionStatus.FAILED
        tx.extra_data = {**(tx.extra_data or {}), "error": reason}
        await self.session.commit()
        _log_state_change(tx, "deposit.failed", error=reason)
        return tx

    async def confirm_withdrawal(self, gateway_reference: str) -> Transaction | None:
        """Settles a payout. The money left the balance back at reservation time."""
        tx = await self.repo.get_by_gateway_reference(gateway_reference)
        if tx is None:
            return None
        if tx.status != TransactionStatus.PENDING:
            return tx

        tx.status = TransactionStatus.COMPLETED
        await self.session.commit()
        _log_state_change(tx, "withdrawal.completed")
        return tx

    async def fail_withdrawal(self, gateway_reference: str, reason: str) -> Transaction | None:
        """Gives back the reservation for a payout the provider refused (S-04)."""
        tx = await self.repo.get_by_gateway_reference(gateway_reference)
        if tx is None:
            return None
        if tx.status != TransactionStatus.PENDING:
            return tx

        await self._release_reservation(tx, reason=reason)
        return tx

    async def _release_reservation(self, tx: Transaction, reason: str) -> None:
        """Returns money reserved for a withdrawal the gateway refused (S-04)."""
        wallet = await self.repo.get_for_update(tx.wallet_id)
        if wallet is not None:
            wallet.balance = wallet.balance + tx.amount

        tx.status = TransactionStatus.FAILED
        tx.extra_data = {**(tx.extra_data or {}), "error": reason}
        await self.session.commit()
        _log_state_change(tx, "withdrawal.reservation_released", error=reason)

    def _assert_active(self, wallet: Wallet) -> None:
        if wallet.status == WalletStatus.FROZEN:
            raise WalletFrozenError("Wallet is frozen")
        if wallet.status == WalletStatus.CLOSED:
            raise WalletFrozenError("Wallet is closed")
