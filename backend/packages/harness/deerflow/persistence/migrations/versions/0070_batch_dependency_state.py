"""Track dependencies blocked before the first lease. Legacy rows stay unknown."""

from importlib import import_module

import sqlalchemy as sa

from deerflow.persistence.migrations._helpers import safe_add_column, safe_drop_column

revision = "0070_batch_dependency_state"
down_revision = "0069_batch_recovery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    safe_add_column("subagent_batch_items", sa.Column("dependency_state", sa.String(16), nullable=True))


def downgrade() -> None:
    # Check before any DDL so a refused downgrade leaves the SQLite schema intact.
    import_module(f"deerflow.persistence.migrations.versions.{down_revision}").check_downgrade()
    safe_drop_column("subagent_batch_items", "dependency_state")
