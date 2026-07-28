"""server default gen_random_uuid() nas chaves primárias

Revision ID: 0002_uuid_default
Revises: 0001_initial
Create Date: 2026-07-28

A DDL de referência (docs/TECHNICAL_SPEC.md §5) pede
`id UUID PRIMARY KEY DEFAULT gen_random_uuid()`. Os ids eram gerados apenas do
lado do Python, o que funciona para toda escrita que passa pelo ORM mas faz um
INSERT em SQL puro falhar por violação de NOT NULL — seed, migração de dados,
script administrativo.

`gen_random_uuid()` é nativa do PostgreSQL desde a versão 13; não requer
extensão.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0002_uuid_default"
down_revision: Union[str, None] = "0001_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABELAS = ("users", "wallets", "transactions")


def upgrade() -> None:
    for tabela in TABELAS:
        op.alter_column(
            tabela,
            "id",
            server_default=sa.text("gen_random_uuid()"),
            existing_type=sa.dialects.postgresql.UUID(as_uuid=True),
            existing_nullable=False,
        )


def downgrade() -> None:
    for tabela in TABELAS:
        op.alter_column(
            tabela,
            "id",
            server_default=None,
            existing_type=sa.dialects.postgresql.UUID(as_uuid=True),
            existing_nullable=False,
        )
