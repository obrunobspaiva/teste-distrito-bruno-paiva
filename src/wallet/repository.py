import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.models import User
from src.wallet.models import Transaction, TransactionStatus, TransactionType, Wallet


class WalletRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_by_user_id(self, user_id: uuid.UUID) -> Wallet | None:
        result = await self.session.execute(select(Wallet).where(Wallet.user_id == user_id))
        return result.scalar_one_or_none()

    async def get_by_user_email(self, email: str) -> Wallet | None:
        """Resolves a transfer recipient (T-01) from their e-mail address."""
        result = await self.session.execute(
            select(Wallet).join(User, User.id == Wallet.user_id).where(User.email == email)
        )
        return result.scalar_one_or_none()

    async def get_for_update(self, wallet_id: uuid.UUID) -> Wallet | None:
        """Acquires a row-level lock. Caller must be inside an open transaction."""
        result = await self.session.execute(
            select(Wallet).where(Wallet.id == wallet_id).with_for_update()
        )
        return result.scalar_one_or_none()

    async def create_transaction(self, **kwargs) -> Transaction:
        tx = Transaction(**kwargs)
        self.session.add(tx)
        await self.session.flush()
        return tx

    async def get_transaction(self, transaction_id: uuid.UUID, wallet_id: uuid.UUID) -> Transaction | None:
        result = await self.session.execute(
            select(Transaction).where(
                Transaction.id == transaction_id,
                Transaction.wallet_id == wallet_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_gateway_reference(self, gateway_reference: str) -> Transaction | None:
        result = await self.session.execute(
            select(Transaction).where(Transaction.gateway_reference == gateway_reference)
        )
        return result.scalar_one_or_none()

    @staticmethod
    def _apply_filters(
        query,
        *,
        type: TransactionType | None = None,
        status: TransactionStatus | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        min_amount: Decimal | None = None,
        max_amount: Decimal | None = None,
    ):
        """The H-02 filter set, shared by listing, aggregation and top-N.

        Keeping it in one place is what stops the agent's tools and the REST
        endpoints from quietly disagreeing about what "last month" means.
        """
        if type:
            query = query.where(Transaction.type == type)
        if status:
            query = query.where(Transaction.status == status)
        if start_date:
            query = query.where(Transaction.created_at >= start_date)
        if end_date:
            query = query.where(Transaction.created_at <= end_date)
        if min_amount is not None:
            query = query.where(Transaction.amount >= min_amount)
        if max_amount is not None:
            query = query.where(Transaction.amount <= max_amount)
        return query

    async def list_transactions(
        self,
        wallet_id: uuid.UUID,
        *,
        page: int = 1,
        page_size: int = 20,
        type: TransactionType | None = None,
        status: TransactionStatus | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        min_amount: Decimal | None = None,
        max_amount: Decimal | None = None,
    ) -> tuple[list[Transaction], int]:
        query = self._apply_filters(
            select(Transaction).where(Transaction.wallet_id == wallet_id),
            type=type,
            status=status,
            start_date=start_date,
            end_date=end_date,
            min_amount=min_amount,
            max_amount=max_amount,
        )

        total = await self.session.scalar(select(func.count()).select_from(query.subquery()))
        rows = await self.session.execute(
            query.order_by(Transaction.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return list(rows.scalars().all()), total or 0

    async def aggregate(
        self,
        wallet_id: uuid.UUID,
        *,
        operation: str,
        type: TransactionType | None = None,
        status: TransactionStatus | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> dict:
        """SUM / AVG / COUNT / MAX / MIN over the wallet's transactions (A-06).

        Aggregating in the database rather than loading rows and summing in
        Python keeps the cost flat as history grows — the agent may well ask
        about a year of data.
        """
        aggregates = {
            "SUM": func.sum(Transaction.amount),
            "AVG": func.avg(Transaction.amount),
            "COUNT": func.count(Transaction.id),
            "MAX": func.max(Transaction.amount),
            "MIN": func.min(Transaction.amount),
        }

        operation = operation.upper()
        if operation not in aggregates:
            raise ValueError(f"Unsupported operation {operation!r}; use one of {sorted(aggregates)}")

        query = self._apply_filters(
            select(aggregates[operation], func.count(Transaction.id)).where(
                Transaction.wallet_id == wallet_id
            ),
            type=type,
            status=status,
            start_date=start_date,
            end_date=end_date,
        )

        value, matched = (await self.session.execute(query)).one()
        return {"operation": operation, "value": value, "count": matched or 0}

    async def get_top_transactions(
        self,
        wallet_id: uuid.UUID,
        *,
        limit: int = 5,
        largest: bool = True,
        type: TransactionType | None = None,
        status: TransactionStatus | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> list[Transaction]:
        """The N largest or smallest transactions in a period."""
        order = Transaction.amount.desc() if largest else Transaction.amount.asc()

        query = self._apply_filters(
            select(Transaction).where(Transaction.wallet_id == wallet_id),
            type=type,
            status=status,
            start_date=start_date,
            end_date=end_date,
        )

        rows = await self.session.execute(query.order_by(order).limit(limit))
        return list(rows.scalars().all())
