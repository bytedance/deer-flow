"""Add resolved custom-agent identity columns and active index on runs.

Revision ID: 0074_run_agent_identity
Revises: 0073_run_final_output
"""

import sqlalchemy as sa
from alembic import op

from deerflow.persistence.migrations._helpers import safe_add_column, safe_drop_column

revision = "0074_run_agent_identity"
down_revision = "0073_run_final_output"
branch_labels = None
depends_on = None

_TABLE = "runs"
_INDEX = "ix_runs_agent_active"
_ACTIVE_WHERE = "status IN ('pending', 'running') AND operation_kind IN ('run', 'agent_delete', 'agent_run_hold') AND agent_name IS NOT NULL"


def upgrade() -> None:
    safe_add_column(_TABLE, sa.Column("agent_name", sa.String(128), nullable=True))
    safe_add_column(_TABLE, sa.Column("agent_owner_user_id", sa.String(64), nullable=True))
    op.create_index(
        _INDEX,
        _TABLE,
        ["agent_owner_user_id", "agent_name"],
        if_not_exists=True,
        sqlite_where=sa.text(_ACTIVE_WHERE),
        postgresql_where=sa.text(_ACTIVE_WHERE),
    )


def downgrade() -> None:
    op.drop_index(_INDEX, table_name=_TABLE, if_exists=True)
    safe_drop_column(_TABLE, "agent_owner_user_id")
    safe_drop_column(_TABLE, "agent_name")
