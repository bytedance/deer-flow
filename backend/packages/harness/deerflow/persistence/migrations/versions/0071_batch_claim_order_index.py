"""Index active batch claim scans by creation cursor.

Revision ID: 0071_batch_claim_order_index
Revises: 0070_group_shared_agents
"""

from alembic import op

revision = "0071_batch_claim_order_index"
down_revision = "0070_group_shared_agents"
branch_labels = None
depends_on = None

_TABLE = "subagent_batches"
_INDEX = "ix_subagent_batches_claim_order"


def upgrade() -> None:
    op.create_index(_INDEX, _TABLE, ["created_at", "id"], if_not_exists=True)


def downgrade() -> None:
    op.drop_index(_INDEX, table_name=_TABLE, if_exists=True)
