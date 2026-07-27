"""
Unit tests for the agent tools built by `build_tools(repo, user_id)`.

These tests must NOT use a real database or make real LLM/HTTP calls.
Use a fake/in-memory WalletRepository so each tool can be exercised in isolation.

The key property under test is DATA SCOPING: every tool must operate exclusively
on data belonging to the `user_id` the tools were built for (BUSINESS_SPEC A-04).
"""
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from src.agent.tools import build_tools
from src.wallet.models import Transaction, TransactionStatus, TransactionType, Wallet, WalletStatus

NOW = datetime(2026, 3, 15, 12, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Fakes — implement these as part of your submission
# ---------------------------------------------------------------------------

class FakeWalletRepository:
    """In-memory replacement for WalletRepository, seeded with transactions
    belonging to more than one user so scoping can be verified."""

    def __init__(self) -> None:
        self.wallets: list[Wallet] = []
        self.transactions: list[Transaction] = []

    def add_wallet(
        self,
        *,
        user_id: uuid.UUID | None = None,
        balance: str = "0.00",
        status: str = WalletStatus.ACTIVE,
        currency: str = "BRL",
    ) -> Wallet:
        wallet = Wallet(
            id=uuid.uuid4(),
            user_id=user_id or uuid.uuid4(),
            balance=Decimal(balance),
            currency=currency,
            status=status,
        )
        self.wallets.append(wallet)
        return wallet

    def add_transaction(
        self,
        wallet: Wallet,
        *,
        amount: str,
        type: str = TransactionType.WITHDRAWAL,
        status: str = TransactionStatus.COMPLETED,
        created_at: datetime | None = None,
    ) -> Transaction:
        tx = Transaction(
            id=uuid.uuid4(),
            wallet_id=wallet.id,
            type=type,
            amount=Decimal(amount),
            balance_before=Decimal("0.00"),
            balance_after=Decimal("0.00"),
            status=status,
            created_at=created_at or NOW,
        )
        self.transactions.append(tx)
        return tx

    # -- the WalletRepository surface the tools depend on --------------------

    async def get_by_user_id(self, user_id: uuid.UUID) -> Wallet | None:
        return next((w for w in self.wallets if w.user_id == user_id), None)

    def _matching(
        self, wallet_id, *, type=None, status=None, start_date=None, end_date=None
    ) -> list[Transaction]:
        rows = [t for t in self.transactions if t.wallet_id == wallet_id]
        if type:
            rows = [t for t in rows if t.type == type]
        if status:
            rows = [t for t in rows if t.status == status]
        if start_date:
            rows = [t for t in rows if t.created_at >= start_date]
        if end_date:
            rows = [t for t in rows if t.created_at <= end_date]
        return rows

    async def list_transactions(
        self, wallet_id, *, page=1, page_size=20, type=None, status=None,
        start_date=None, end_date=None, min_amount=None, max_amount=None,
    ):
        rows = self._matching(
            wallet_id, type=type, status=status, start_date=start_date, end_date=end_date
        )
        rows.sort(key=lambda t: t.created_at, reverse=True)
        return rows[:page_size], len(rows)

    async def aggregate(
        self, wallet_id, *, operation, type=None, status=None, start_date=None, end_date=None
    ):
        operation = operation.upper()
        if operation not in {"SUM", "AVG", "COUNT", "MAX", "MIN"}:
            raise ValueError(f"Unsupported operation {operation!r}")

        rows = self._matching(
            wallet_id, type=type, status=status, start_date=start_date, end_date=end_date
        )
        amounts = [t.amount for t in rows]

        if operation == "COUNT":
            value = len(amounts)
        elif not amounts:
            value = None
        elif operation == "SUM":
            value = sum(amounts)
        elif operation == "AVG":
            value = sum(amounts) / len(amounts)
        elif operation == "MAX":
            value = max(amounts)
        else:
            value = min(amounts)

        return {"operation": operation, "value": value, "count": len(rows)}

    async def get_top_transactions(
        self, wallet_id, *, limit=5, largest=True, type=None, status=None,
        start_date=None, end_date=None,
    ):
        rows = self._matching(
            wallet_id, type=type, status=status, start_date=start_date, end_date=end_date
        )
        rows.sort(key=lambda t: t.amount, reverse=largest)
        return rows[:limit]

    async def get_transaction(self, transaction_id, wallet_id):
        return next(
            (t for t in self.transactions if t.id == transaction_id and t.wallet_id == wallet_id),
            None,
        )


def tools_for(repo: FakeWalletRepository, user_id: uuid.UUID) -> dict:
    return {t.name: t for t in build_tools(repo, user_id)}


def two_users() -> tuple[FakeWalletRepository, Wallet, Wallet]:
    """Seeds wallets for user A and user B so scoping can be verified."""
    repo = FakeWalletRepository()
    alice = repo.add_wallet(balance="500.00")
    bob = repo.add_wallet(balance="900.00")
    return repo, alice, bob


# ---------------------------------------------------------------------------
# get_wallet_summary
# ---------------------------------------------------------------------------

class TestGetWalletSummary:
    async def test_returns_balance_status_and_currency_for_the_user(self):
        repo, alice, _ = two_users()

        result = await tools_for(repo, alice.user_id)["get_wallet_summary"].ainvoke({})

        assert result["balance"] == "500.00"
        assert result["status"] == WalletStatus.ACTIVE
        assert result["currency"] == "BRL"

    async def test_returns_the_scoped_users_wallet_not_another(self):
        repo, alice, bob = two_users()

        as_alice = await tools_for(repo, alice.user_id)["get_wallet_summary"].ainvoke({})
        as_bob = await tools_for(repo, bob.user_id)["get_wallet_summary"].ainvoke({})

        assert as_alice["balance"] == "500.00"
        assert as_bob["balance"] == "900.00"

    async def test_handles_user_without_wallet(self):
        repo = FakeWalletRepository()

        result = await tools_for(repo, uuid.uuid4())["get_wallet_summary"].ainvoke({})

        assert "error" in result


# ---------------------------------------------------------------------------
# list_transactions
# ---------------------------------------------------------------------------

class TestListTransactions:
    async def test_only_returns_transactions_for_the_scoped_user(self):
        repo, alice, bob = two_users()
        repo.add_transaction(alice, amount="10.00")
        repo.add_transaction(bob, amount="999.00")
        repo.add_transaction(bob, amount="888.00")

        result = await tools_for(repo, alice.user_id)["list_transactions"].ainvoke({})

        assert result["total"] == 1
        amounts = {item["amount"] for item in result["items"]}
        assert amounts == {"10.00"}
        assert "999.00" not in amounts

    async def test_applies_type_and_status_filters(self):
        repo, alice, _ = two_users()
        repo.add_transaction(alice, amount="10.00", type=TransactionType.DEPOSIT)
        repo.add_transaction(alice, amount="20.00", type=TransactionType.WITHDRAWAL)
        repo.add_transaction(
            alice, amount="30.00", type=TransactionType.DEPOSIT,
            status=TransactionStatus.PENDING,
        )
        tool = tools_for(repo, alice.user_id)["list_transactions"]

        deposits = await tool.ainvoke({"type": "DEPOSIT"})
        completed = await tool.ainvoke({"status": "COMPLETED"})

        assert deposits["total"] == 2
        assert completed["total"] == 2

    async def test_filters_by_date_range(self):
        repo, alice, _ = two_users()
        repo.add_transaction(alice, amount="10.00", created_at=NOW - timedelta(days=40))
        repo.add_transaction(alice, amount="20.00", created_at=NOW)
        tool = tools_for(repo, alice.user_id)["list_transactions"]

        recent = await tool.ainvoke({"start_date": "2026-03-01"})

        assert recent["total"] == 1
        assert recent["items"][0]["amount"] == "20.00"

    async def test_end_date_includes_the_whole_day(self):
        # A bare end date must not silently drop transactions made that day.
        repo, alice, _ = two_users()
        repo.add_transaction(
            alice, amount="10.00", created_at=datetime(2026, 3, 15, 18, 30, tzinfo=timezone.utc)
        )

        result = await tools_for(repo, alice.user_id)["list_transactions"].ainvoke(
            {"end_date": "2026-03-15"}
        )

        assert result["total"] == 1

    async def test_returns_empty_result_when_nothing_matches(self):
        repo, alice, _ = two_users()

        result = await tools_for(repo, alice.user_id)["list_transactions"].ainvoke(
            {"type": "DEPOSIT"}
        )

        assert result["total"] == 0
        assert result["items"] == []


# ---------------------------------------------------------------------------
# aggregate_transactions
# ---------------------------------------------------------------------------

class TestAggregateTransactions:
    async def test_sum_over_withdrawals(self):
        repo, alice, _ = two_users()
        repo.add_transaction(alice, amount="100.00", type=TransactionType.WITHDRAWAL)
        repo.add_transaction(alice, amount="50.00", type=TransactionType.WITHDRAWAL)
        repo.add_transaction(alice, amount="900.00", type=TransactionType.DEPOSIT)

        result = await tools_for(repo, alice.user_id)["aggregate_transactions"].ainvoke(
            {"operation": "SUM", "type": "WITHDRAWAL"}
        )

        assert result["value"] == "150.00"
        assert result["matching_transactions"] == 2

    async def test_count_and_avg(self):
        repo, alice, _ = two_users()
        repo.add_transaction(alice, amount="100.00")
        repo.add_transaction(alice, amount="200.00")
        tool = tools_for(repo, alice.user_id)["aggregate_transactions"]

        count = await tool.ainvoke({"operation": "COUNT"})
        avg = await tool.ainvoke({"operation": "AVG"})

        assert count["value"] == 2
        assert avg["value"] == "150.00"

    async def test_max_and_min(self):
        repo, alice, _ = two_users()
        repo.add_transaction(alice, amount="10.00")
        repo.add_transaction(alice, amount="700.00")
        tool = tools_for(repo, alice.user_id)["aggregate_transactions"]

        assert (await tool.ainvoke({"operation": "MAX"}))["value"] == "700.00"
        assert (await tool.ainvoke({"operation": "MIN"}))["value"] == "10.00"

    async def test_aggregation_is_scoped_to_user(self):
        repo, alice, bob = two_users()
        repo.add_transaction(alice, amount="100.00")
        repo.add_transaction(bob, amount="5000.00")

        result = await tools_for(repo, alice.user_id)["aggregate_transactions"].ainvoke(
            {"operation": "SUM"}
        )

        assert result["value"] == "100.00"

    async def test_handles_no_matching_transactions(self):
        repo, alice, _ = two_users()

        result = await tools_for(repo, alice.user_id)["aggregate_transactions"].ainvoke(
            {"operation": "SUM"}
        )

        assert result["value"] is None
        assert result["matching_transactions"] == 0

    async def test_rejects_an_unsupported_operation(self):
        repo, alice, _ = two_users()

        result = await tools_for(repo, alice.user_id)["aggregate_transactions"].ainvoke(
            {"operation": "MEDIAN"}
        )

        assert "error" in result


# ---------------------------------------------------------------------------
# get_top_transactions
# ---------------------------------------------------------------------------

class TestGetTopTransactions:
    async def test_returns_n_largest(self):
        repo, alice, _ = two_users()
        for amount in ["10.00", "500.00", "70.00"]:
            repo.add_transaction(alice, amount=amount)

        result = await tools_for(repo, alice.user_id)["get_top_transactions"].ainvoke({"n": 2})

        assert [item["amount"] for item in result["items"]] == ["500.00", "70.00"]

    async def test_returns_n_smallest(self):
        repo, alice, _ = two_users()
        for amount in ["10.00", "500.00", "70.00"]:
            repo.add_transaction(alice, amount=amount)

        result = await tools_for(repo, alice.user_id)["get_top_transactions"].ainvoke(
            {"n": 2, "order": "smallest"}
        )

        assert [item["amount"] for item in result["items"]] == ["10.00", "70.00"]

    async def test_is_scoped_to_the_user(self):
        repo, alice, bob = two_users()
        repo.add_transaction(alice, amount="10.00")
        repo.add_transaction(bob, amount="9999.00")

        result = await tools_for(repo, alice.user_id)["get_top_transactions"].ainvoke({})

        assert [item["amount"] for item in result["items"]] == ["10.00"]


# ---------------------------------------------------------------------------
# get_transaction_detail
# ---------------------------------------------------------------------------

class TestGetTransactionDetail:
    async def test_returns_detail_for_owned_transaction(self):
        repo, alice, _ = two_users()
        tx = repo.add_transaction(alice, amount="42.00")

        result = await tools_for(repo, alice.user_id)["get_transaction_detail"].ainvoke(
            {"transaction_id": str(tx.id)}
        )

        assert result["id"] == str(tx.id)
        assert result["amount"] == "42.00"
        assert "balance_before" in result

    async def test_refuses_transaction_belonging_to_another_user(self):
        # Requesting another user's transaction id must NOT leak its data.
        repo, alice, bob = two_users()
        bobs_tx = repo.add_transaction(bob, amount="9999.00")

        result = await tools_for(repo, alice.user_id)["get_transaction_detail"].ainvoke(
            {"transaction_id": str(bobs_tx.id)}
        )

        assert "error" in result
        assert "9999.00" not in str(result)

    async def test_another_users_transaction_is_indistinguishable_from_a_missing_one(self):
        # Otherwise the error message itself confirms which ids exist.
        repo, alice, bob = two_users()
        bobs_tx = repo.add_transaction(bob, amount="9999.00")
        tool = tools_for(repo, alice.user_id)["get_transaction_detail"]

        someone_elses = await tool.ainvoke({"transaction_id": str(bobs_tx.id)})
        never_existed = await tool.ainvoke({"transaction_id": str(uuid.uuid4())})

        assert someone_elses == never_existed

    async def test_handles_a_malformed_id(self):
        repo, alice, _ = two_users()

        result = await tools_for(repo, alice.user_id)["get_transaction_detail"].ainvoke(
            {"transaction_id": "not-a-uuid"}
        )

        assert "error" in result
