"""Keep observed custom skill names with the durable run evidence seal."""

import sqlalchemy as sa

from deerflow.persistence.migrations._helpers import safe_add_column, safe_drop_column

revision = "0073_skill_observations"
down_revision = "0072_scheduled_cron_cursor"
branch_labels = None
depends_on = None


def upgrade() -> None:
    safe_add_column("runs", sa.Column("evidence_skill_observations", sa.JSON(none_as_null=True), nullable=True))


def downgrade() -> None:
    safe_drop_column("runs", "evidence_skill_observations")
