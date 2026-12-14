"""one account_txn per statement row (partial unique index on account_txn.bank_txn_id)

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-15 12:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0004'
down_revision: Union[str, None] = '0003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # keep the first match per statement row; unlink any later duplicates so the index can be built
    op.execute(
        "UPDATE account_txn SET bank_txn_id = NULL WHERE bank_txn_id IS NOT NULL AND id NOT IN "
        "(SELECT MIN(id) FROM account_txn WHERE bank_txn_id IS NOT NULL GROUP BY bank_txn_id)"
    )
    op.create_index('uq_account_txn_bank_txn', 'account_txn', ['bank_txn_id'], unique=True,
                    sqlite_where=sa.text('bank_txn_id IS NOT NULL'))


def downgrade() -> None:
    op.drop_index('uq_account_txn_bank_txn', table_name='account_txn')
