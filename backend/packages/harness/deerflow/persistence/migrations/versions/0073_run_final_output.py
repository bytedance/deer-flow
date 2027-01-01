"""Store the optional structured output with the terminal run decision."""

import sqlalchemy as sa

from deerflow.persistence.migrations._helpers import safe_add_column, safe_drop_column

revision = "0073_run_final_output"
down_revision = "0072_scheduled_cron_cursor"
branch_labels = None
depends_on = None


def upgrade() -> None:
    safe_add_column("runs", sa.Column("final_output", sa.JSON(), nullable=True))


def downgrade() -> None:
    safe_drop_column("runs", "final_output")
