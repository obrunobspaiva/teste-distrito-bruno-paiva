"""initial schema: users, wallets, transactions

Revision ID: 0001_initial
Revises:
Create Date: 2026-07-27

Mirrors the reference DDL in docs/TECHNICAL_SPEC.md §5 and the ORM models in
src/auth/models.py and src/wallet/models.py. Both paths must stay in sync: the
test suite builds its schema with Base.metadata.create_all, production uses this
migration.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("hashed_password", sa.String(length=255), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
        sa.UniqueConstraint("email", name=op.f("uq_users_email")),
    )

    op.create_table(
        "wallets",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "balance",
            sa.Numeric(precision=18, scale=2),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "currency",
            sa.String(length=3),
            server_default=sa.text("'BRL'"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'ACTIVE'"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        # Bare name — the naming convention on Base.metadata expands it to
        # "ck_wallets_balance_non_negative", matching the ORM model.
        sa.CheckConstraint("balance >= 0", name="balance_non_negative"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name=op.f("fk_wallets_user_id_users")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_wallets")),
        # W-01: exactly one wallet per user.
        sa.UniqueConstraint("user_id", name=op.f("uq_wallets_user_id")),
    )

    op.create_table(
        "transactions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("wallet_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("type", sa.String(length=30), nullable=False),
        sa.Column("amount", sa.Numeric(precision=18, scale=2), nullable=False),
        sa.Column("balance_before", sa.Numeric(precision=18, scale=2), nullable=False),
        sa.Column("balance_after", sa.Numeric(precision=18, scale=2), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'PENDING'"),
            nullable=False,
        ),
        sa.Column("description", sa.String(length=500), nullable=True),
        sa.Column("counterpart_transaction_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("gateway_reference", sa.String(length=255), nullable=True),
        sa.Column("metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("amount > 0", name="amount_positive"),
        sa.ForeignKeyConstraint(
            ["counterpart_transaction_id"],
            ["transactions.id"],
            name=op.f("fk_transactions_counterpart_transaction_id_transactions"),
        ),
        sa.ForeignKeyConstraint(
            ["wallet_id"], ["wallets.id"], name=op.f("fk_transactions_wallet_id_wallets")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_transactions")),
        # D-05: the idempotency key for gateway webhooks.
        sa.UniqueConstraint("gateway_reference", name=op.f("uq_transactions_gateway_reference")),
    )

    # History listing is always "this wallet, newest first" (H-01).
    op.create_index(
        "idx_transactions_wallet_created",
        "transactions",
        ["wallet_id", sa.text("created_at DESC")],
    )
    op.create_index("idx_transactions_type", "transactions", ["wallet_id", "type"])
    op.create_index("idx_transactions_status", "transactions", ["wallet_id", "status"])


def downgrade() -> None:
    op.drop_index("idx_transactions_status", table_name="transactions")
    op.drop_index("idx_transactions_type", table_name="transactions")
    op.drop_index("idx_transactions_wallet_created", table_name="transactions")
    op.drop_table("transactions")
    op.drop_table("wallets")
    op.drop_table("users")
