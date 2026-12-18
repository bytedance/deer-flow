"""Delay a batch item's next attempt after a provider outage."""

import sqlalchemy as sa

from deerflow.persistence.migrations._helpers import safe_add_column, safe_drop_column

revision = "0067_batch_item_provider_backoff"
down_revision = "0066_coord_task_list_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    safe_add_column("subagent_batch_items", sa.Column("not_before", sa.DateTime(timezone=True), nullable=True))
    safe_add_column("subagent_batch_items", sa.Column("provider_retries", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    safe_drop_column("subagent_batch_items", "provider_retries")
    safe_drop_column("subagent_batch_items", "not_before")
