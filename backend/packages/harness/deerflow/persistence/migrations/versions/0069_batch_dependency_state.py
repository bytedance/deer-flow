"""Track dependencies blocked before the first lease. Legacy rows stay unknown."""

import sqlalchemy as sa

from deerflow.persistence.migrations._helpers import safe_add_column, safe_drop_column

revision = "0069_batch_dependency_state"
down_revision = "0068_coordination_parent_thread"
branch_labels = None
depends_on = None


def upgrade() -> None:
    safe_add_column("subagent_batch_items", sa.Column("dependency_state", sa.String(16), nullable=True))


def downgrade() -> None:
    safe_drop_column("subagent_batch_items", "dependency_state")
