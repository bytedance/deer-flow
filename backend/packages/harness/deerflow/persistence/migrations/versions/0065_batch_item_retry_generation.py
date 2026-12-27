"""Persist a generation for explicit batch item retries."""

import sqlalchemy as sa

from deerflow.persistence.migrations._helpers import safe_add_column, safe_drop_column

revision = "0065_batch_item_retry_generation"
down_revision = "0064_coordination_channel_origin"
branch_labels = None
depends_on = None


def upgrade() -> None:
    safe_add_column("subagent_batch_items", sa.Column("retry_generation", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    safe_drop_column("subagent_batch_items", "retry_generation")
