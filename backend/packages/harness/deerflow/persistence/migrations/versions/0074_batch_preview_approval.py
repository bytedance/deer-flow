"""Store durable batch preview approval."""

import sqlalchemy as sa
from alembic import op

from deerflow.persistence.migrations._helpers import safe_add_column, safe_drop_column

revision = "0074_batch_preview_approval"
down_revision = "0073_run_final_output"
branch_labels = None
depends_on = None


def upgrade() -> None:
    safe_add_column("subagent_batches", sa.Column("preview_count", sa.Integer(), nullable=True))
    safe_add_column("subagent_batches", sa.Column("preview_approved_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        # Prevent a submission from inserting held items after the check.
        bind.execute(sa.text("LOCK TABLE subagent_batches IN ACCESS EXCLUSIVE MODE"))
    if bind.execute(sa.text("SELECT 1 FROM subagent_batch_items WHERE status = 'held' LIMIT 1")).first():
        raise RuntimeError("Cannot downgrade while batch items await preview approval; approve or cancel those batches first")
    safe_drop_column("subagent_batches", "preview_approved_at")
    safe_drop_column("subagent_batches", "preview_count")
