"""Persist the last successful batch claim turn for fair scheduling."""

import sqlalchemy as sa
from alembic import op

from deerflow.persistence.migrations._helpers import safe_add_column, safe_drop_column

revision = "0073_batch_claim_turn"
down_revision = "0072_scheduled_cron_cursor"
branch_labels = None
depends_on = None

_TABLE = "subagent_batches"
_INDEXES = {
    "ix_subagent_batches_claim_turn": ["last_claim_turn"],
    "ix_subagent_batches_owner_claim_turn": ["user_id", "last_claim_turn"],
}


def upgrade() -> None:
    safe_add_column(_TABLE, sa.Column("last_claim_turn", sa.BigInteger(), nullable=True))
    for name, columns in _INDEXES.items():
        op.create_index(name, _TABLE, columns, if_not_exists=True)


def downgrade() -> None:
    for name in _INDEXES:
        op.drop_index(name, table_name=_TABLE, if_exists=True)
    safe_drop_column(_TABLE, "last_claim_turn")
