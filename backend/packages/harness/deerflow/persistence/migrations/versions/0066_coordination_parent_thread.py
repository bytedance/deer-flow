"""Record the conversation that started a persistent worker."""

import sqlalchemy as sa
from alembic import op

from deerflow.persistence.migrations._helpers import safe_add_column, safe_drop_column

revision = "0066_coordination_parent_thread"
down_revision = "0065_batch_item_retry_generation"
branch_labels = None
depends_on = None

_TABLE = "coord_tasks"
_INDEX = "ix_coord_tasks_owner_parent_thread"


def upgrade() -> None:
    safe_add_column(_TABLE, sa.Column("parent_thread_id", sa.String(64), nullable=True))
    safe_add_column(_TABLE, sa.Column("parent_run_id", sa.String(64), nullable=True))
    safe_add_column(_TABLE, sa.Column("title", sa.String(200), nullable=True))
    safe_add_column(_TABLE, sa.Column("wakeup_state", sa.JSON(none_as_null=True), nullable=True))
    op.create_index(_INDEX, _TABLE, ["owner_id", "parent_thread_id"], if_not_exists=True)


def downgrade() -> None:
    op.drop_index(_INDEX, table_name=_TABLE, if_exists=True)
    for name in ("wakeup_state", "title", "parent_run_id", "parent_thread_id"):
        safe_drop_column(_TABLE, name)
