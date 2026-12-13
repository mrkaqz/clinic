"""dividend_advance.account_txn_id (manual advances keyed as account_txn)

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-14 12:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0003'
down_revision: Union[str, None] = '0002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('dividend_advance', schema=None) as batch_op:
        batch_op.add_column(sa.Column('account_txn_id', sa.Integer(), nullable=True))
        batch_op.create_foreign_key('fk_dividend_advance_account_txn', 'account_txn', ['account_txn_id'], ['id'])
        batch_op.create_unique_constraint('uq_dividend_advance_account_txn', ['account_txn_id'])


def downgrade() -> None:
    with op.batch_alter_table('dividend_advance', schema=None) as batch_op:
        batch_op.drop_constraint('uq_dividend_advance_account_txn', type_='unique')
        batch_op.drop_constraint('fk_dividend_advance_account_txn', type_='foreignkey')
        batch_op.drop_column('account_txn_id')
