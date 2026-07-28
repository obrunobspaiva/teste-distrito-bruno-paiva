import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from langchain_core.tools import BaseTool, tool

from src.wallet.models import Transaction
from src.wallet.repository import WalletRepository


def _parse_date(value: Optional[str], *, end_of_day: bool = False) -> datetime | None:
    """Turns an ISO 8601 string from the LLM into a timezone-aware datetime.

    The timestamp columns are TIMESTAMPTZ, so a naive datetime would compare
    against an unspecified offset. A bare date used as an upper bound is pushed
    to the end of that day — otherwise "up to 2026-03-31" would silently exclude
    everything that happened on the 31st.
    """
    if not value:
        return None

    parsed = datetime.fromisoformat(value)

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)

    is_bare_date = len(value.strip()) == 10
    if end_of_day and is_bare_date:
        parsed = parsed.replace(hour=23, minute=59, second=59, microsecond=999999)

    return parsed


def _money(value: Decimal | None) -> str | None:
    """Amounts cross into the LLM as strings — floats would lose cents."""
    return None if value is None else str(Decimal(value).quantize(Decimal("0.01")))


def _serialize(tx: Transaction, currency: str) -> dict:
    return {
        "id": str(tx.id),
        "type": tx.type,
        "amount": _money(tx.amount),
        # Same rule as the REST record (H-03): the currency comes from the
        # wallet, since a transaction has no currency column of its own.
        "currency": currency,
        "status": tx.status,
        "description": tx.description,
        "counterpart_transaction_id": (
            str(tx.counterpart_transaction_id) if tx.counterpart_transaction_id else None
        ),
        "gateway_reference": tx.gateway_reference,
        "created_at": tx.created_at.isoformat() if tx.created_at else None,
    }


def build_tools(repo: WalletRepository, user_id: uuid.UUID) -> list[BaseTool]:
    """
    Returns a list of LangChain tools scoped to a specific user.
    All tool queries must operate exclusively on data belonging to user_id.
    """

    # A-04 is enforced structurally rather than by trusting the model: `user_id`
    # is a closure variable the LLM can neither see nor pass, and every tool
    # resolves the wallet from it before touching a transaction. No tool accepts
    # a wallet or user identifier as an argument, so there is nothing for a
    # prompt injection to override.
    async def _wallet():
        return await repo.get_by_user_id(user_id)

    @tool
    async def get_wallet_summary() -> dict:
        """Returns the current wallet balance, status, and metadata."""
        wallet = await _wallet()
        if wallet is None:
            return {"error": "No wallet found for this user."}

        return {
            "balance": _money(wallet.balance),
            "currency": wallet.currency,
            "status": wallet.status,
            "updated_at": wallet.updated_at.isoformat() if wallet.updated_at else None,
        }

    @tool
    async def list_transactions(
        type: Optional[str] = None,
        status: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        limit: int = 20,
    ) -> dict:
        """
        Returns a paginated list of transactions.
        type: DEPOSIT | WITHDRAWAL | TRANSFER_DEBIT | TRANSFER_CREDIT
        status: PENDING | COMPLETED | FAILED | REVERSED
        start_date / end_date: ISO 8601 date strings (e.g. '2026-01-01')
        """
        wallet = await _wallet()
        if wallet is None:
            return {"error": "No wallet found for this user.", "items": [], "total": 0}

        items, total = await repo.list_transactions(
            wallet.id,
            page=1,
            page_size=max(1, min(limit, 100)),
            type=type,
            status=status,
            start_date=_parse_date(start_date),
            end_date=_parse_date(end_date, end_of_day=True),
        )

        return {
            "items": [_serialize(tx, wallet.currency) for tx in items],
            "total": total,
        }

    @tool
    async def aggregate_transactions(
        operation: str,
        type: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> dict:
        """
        Computes an aggregation over the user's transactions.
        operation: SUM | AVG | COUNT | MAX | MIN
        type: optional transaction type filter
        """
        wallet = await _wallet()
        if wallet is None:
            return {"error": "No wallet found for this user."}

        try:
            result = await repo.aggregate(
                wallet.id,
                operation=operation,
                type=type,
                start_date=_parse_date(start_date),
                end_date=_parse_date(end_date, end_of_day=True),
            )
        except ValueError as exc:
            return {"error": str(exc)}

        value = result["value"]
        return {
            "operation": result["operation"],
            # COUNT is a plain integer; the others are money.
            "value": value if result["operation"] == "COUNT" else _money(value),
            "matching_transactions": result["count"],
        }

    @tool
    async def get_top_transactions(
        n: int = 5,
        order: str = "largest",
        type: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> dict:
        """
        Returns the N largest or smallest transactions.
        order: 'largest' | 'smallest'
        """
        wallet = await _wallet()
        if wallet is None:
            return {"error": "No wallet found for this user.", "items": []}

        items = await repo.get_top_transactions(
            wallet.id,
            limit=max(1, min(n, 50)),
            largest=order.lower() != "smallest",
            type=type,
            start_date=_parse_date(start_date),
            end_date=_parse_date(end_date, end_of_day=True),
        )

        return {
            "items": [_serialize(tx, wallet.currency) for tx in items],
            "order": order,
        }

    @tool
    async def get_transaction_detail(transaction_id: str) -> dict:
        """Returns full details of a single transaction by its UUID."""
        wallet = await _wallet()
        if wallet is None:
            return {"error": "No wallet found for this user."}

        try:
            parsed_id = uuid.UUID(transaction_id)
        except ValueError:
            return {"error": f"{transaction_id!r} is not a valid transaction id."}

        # Scoped by wallet_id: another user's transaction resolves to nothing,
        # and the answer is identical to a genuinely missing one — so a probe
        # cannot tell an existing transaction from a non-existent one.
        tx = await repo.get_transaction(parsed_id, wallet.id)
        if tx is None:
            return {"error": "Transaction not found."}

        return {
            **_serialize(tx, wallet.currency),
            "balance_before": _money(tx.balance_before),
            "balance_after": _money(tx.balance_after),
        }

    return [
        get_wallet_summary,
        list_transactions,
        aggregate_transactions,
        get_top_transactions,
        get_transaction_detail,
    ]
