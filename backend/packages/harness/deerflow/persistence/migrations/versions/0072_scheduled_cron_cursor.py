"""Retain the local time and offset of a pending fixed-time cron occurrence."""

import sqlalchemy as sa

from deerflow.persistence.migrations._helpers import safe_add_column, safe_drop_column

revision = "0072_scheduled_cron_cursor"
down_revision = "0071_batch_claim_order_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    safe_add_column("scheduled_tasks", sa.Column("cron_cursor_local", sa.String(40), nullable=True))


def downgrade() -> None:
    safe_drop_column("scheduled_tasks", "cron_cursor_local")
